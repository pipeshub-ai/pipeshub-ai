"""``search_entities`` operation — semantic lookup over knowledge-graph
entities (departments, categories, subcategories, topics, languages, record
groups, record titles), limited to what the user can access.

Access is decided by ``app.modules.retrieval.entity_permissions``; this module
only shapes the result for the model and remembers the returned ids for
``find_records_by_entity`` and ``search(entity_ids=[...])``.
"""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.ops.entity_filters import (
    dates_note,
    limited_scope_note,
    load_entity_access_context,
    remember_entities,
)
from app.agents.actions.knowledge_graph.views import (
    _compact_date,
    _short,
    _trunc,
    unnamed_sources_note,
)
from app.agents.agent_loop.knowledge_graph_policy import knowledge_graph_policy_in
from app.config.constants.arangodb import CollectionNames, EntityRelations
from app.models.source_dates import RecordDates
from app.modules.agents.chat_extension import get_chat_extension
from app.modules.agents.context.named_sources import nameable_source_ids
from app.modules.agents.privacy.ledger import (
    note_named,
    note_shown,
    note_unnamed,
    remember_named,
)
from app.modules.agents.qna.chat_state import remember_record_ids
from app.modules.named_entities.domain.kinds import (
    VALUE_KINDS,
    VECTOR_KINDS,
    EntityKind,
    kind_family,
)
from app.modules.retrieval.context.hit_choice import choice_note
from app.modules.retrieval.entity_permissions import (
    NAMED_ENTITY_TYPE,
    ORGANIZATION_ENTITY_TYPE,
    PERSON_ENTITY_TYPE,
    PREVIEW_RECORD_COUNT,
    RECORD_ENTITY_TYPE,
    RECORD_GROUP_ENTITY_TYPE,
    SEARCH_DEADLINE_SECONDS,
    SEARCHABLE_ENTITY_TYPES,
    EntityAccessContext,
    EntityAccessError,
    EntityHit,
    EntitySearchHits,
    EntitySearchTimedOut,
    admit,
    admitted_node_ids,
    search_entities_for_user,
    with_more_records,
)
from app.modules.retrieval.provenance import graph_record_refs, note_retrieved_by
from app.modules.retrieval.title_hits import MIN_TITLE_COSINE, TITLE_SEARCH_TOP_K
from app.utils.chat_helpers import get_record_id_shortener_if_enabled
from app.utils.embedding_retry import (
    is_query_embedding_failure,
    is_quota_exhausted,
)
from app.utils.error_class import classify_error, innermost_type
from app.utils.not_indexed import not_indexed_note

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.modules.agents.qna.chat_state import ChatState
    from app.modules.retrieval.context.hit_choice import HitChoice
    from app.modules.transformers.entity_vectorstore import EntityVectorStore
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.utils.chat_helpers import RecordIdShortener

logger = logging.getLogger(__name__)

NAMED_ENTITIES_DISABLED_MSG = "Named-entity lookup is not enabled."

ENTITY_SEARCH_DISABLED_MSG = "Entity search is not enabled."

_MAX_TOP_K = 25
_DEFAULT_TOP_K = 10
_PREVIEW_ENTITY_COUNT = 3
MAX_QUERIES = 5


_ENTITY_KIND_NAMES: frozenset[str] = frozenset(kind.value for kind in EntityKind)


# Told to the agent with results the deadline cut short, so that a match
# missing from them is not read as one the user cannot reach.
INCOMPLETE_NOTE = (
    "Time ran out before every match could be checked against your access, so an entity "
    "you can reach may be missing. Every result listed is one you can access. "
    "Search again for the rest, or use knowledgegraph__search."
)


# Said only when it changes the answer: a kind search whose unfiltered candidates filled their request while an app's
# kind facets are still being written, so an entity of the kind may rank below them.
PREPARING_NOTE = (
    "Some sources are still being prepared for searches by kind, so only their closest matches were checked and an "
    "entity of this kind you can reach may be missing. Every result listed is one you can access. Search again "
    "with a more specific name, or later."
)


def _mark_incomplete(payload: dict[str, Any], hits: list[EntityHit], *, others_incomplete: bool = False) -> None:
    # Only ``EntitySearchHits`` reports a cut-short search; any other list is complete.
    searched = hits if isinstance(hits, EntitySearchHits) else None
    notes = []
    if others_incomplete or (searched is not None and searched.timed_out):
        notes.append(INCOMPLETE_NOTE)
    if searched is not None and searched.preparing:
        notes.append(PREPARING_NOTE)
    if notes:
        payload["incomplete"] = True
        payload["incompleteNote"] = " ".join(notes)


# The MCP search cannot be narrowed to people or organisations, and the note is the same on
# every surface, so it offers narrowing only to the other types.
_NARROWABLE_TYPES: frozenset[str] = SEARCHABLE_ENTITY_TYPES - {PERSON_ENTITY_TYPE, ORGANIZATION_ENTITY_TYPE}


def more_note(cut_by_type: dict[str, int]) -> str:
    cut = ", ".join(f"{count} {entity_type}" for entity_type, count in cut_by_type.items())
    narrowable = [t for t in cut_by_type if t in _NARROWABLE_TYPES]
    how = (
        f"Search again narrowed to {' or '.join(narrowable)}, or ask for more results."
        if narrowable else "Ask for more results to see them."
    )
    return f"More entities you can access whose names match the query were left out (at least {cut}). {how}"


# The cut hits compared with the query, best-ranked first, and the time that may take: the
# signal is a hint, so it costs one small embedding batch and never holds the answer back.
_MAX_COMPARED_CUT = 20
_CUT_COMPARE_SECONDS = 1.5


def _count_by_type(hits: list[EntityHit]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for hit in hits:
        counts[hit.entity_type] = counts.get(hit.entity_type, 0) + 1
    # Sorted so one answer always reads the same.
    return dict(sorted(counts.items()))


async def _matching_cut(
    store: "EntityVectorStore", query: str, hits: list[EntityHit], *, search_deadline: float,
) -> list[EntityHit]:
    """The hits cut at the limit whose names match ``query``. The vector search has no score
    floor, so most cut hits are only nearest neighbours: counting those would say "more
    matched" on nearly every search.

    A cut happens on most searches, so this runs on most of them: it compares only the
    best-ranked cut names, within its own short budget and never past ``search_deadline``.
    The query's vector is the one the search already computed (the store caches it), so
    only the names are embedded."""
    cut = (hits.cut if isinstance(hits, EntitySearchHits) else [])[:_MAX_COMPARED_CUT]
    budget = min(_CUT_COMPARE_SECONDS, search_deadline - time.monotonic())
    if not cut or budget <= 0:
        return []
    try:
        cosines = await asyncio.wait_for(store.dense_similarities(query, [h.name for h in cut]), timeout=budget)
    except Exception:
        # The signal is a hint: without it the answer is what it was before, never wrong.
        logger.warning("search_entities: the names cut at the limit could not be compared", exc_info=True)
        return []
    return [h for h, c in zip(cut, cosines) if c >= MIN_TITLE_COSINE]


def _mark_more(payload: dict[str, Any], cut: list[EntityHit], *, say_how_many: bool = True) -> None:
    if cut and not say_how_many:
        # Others read the answer, and may not be able to open what these are known from.
        payload.update(more=True, moreNote="More entities match than are listed; narrow the query or the entity types.")
    elif cut:
        counts = _count_by_type(cut)
        payload.update(more=True, moreByType=counts, moreNote=more_note(counts))


def _other_types_failed_note(query: str, types: list[str], *, compared: bool) -> str:
    if not compared:
        return (
            f"The names returned could not be compared with {query!r}, so entities of other types "
            "were not searched; the entity meant may be of another type. Search again without "
            "entity_types."
        )
    return (
        f"No returned name matched {query!r} among the entity types asked for ({', '.join(types)}), "
        "and entities of other types could not be searched, so the entity meant may be of "
        "another type. Search again without entity_types."
    )


def _other_types_note(query: str, types: list[str]) -> str:
    return (
        f"No returned name matched {query!r} among the entity types asked for ({', '.join(types)}). "
        "These matches are of other types and may be what was meant. Omit entity_types "
        "unless the user named the kind of thing they want."
    )


# Words models put in entity_types that are not entity types, with the type
# that holds them.
_TYPE_HINTS: dict[str, str] = {
    "project": "a Jira project or Confluence space is 'record_group'; an epic or initiative is 'record'",
    "epic": "an epic is a 'record'",
    "issue": "an issue or ticket is a 'record'",
    "ticket": "an issue or ticket is a 'record'",
    "task": "a task is a 'record'",
    "page": "a page, document or file is a 'record'",
    "document": "a page, document or file is a 'record'",
    "file": "a page, document or file is a 'record'",
    "space": "a Confluence space is a 'record_group'",
    "channel": "a channel is a 'record_group'",
    "folder": "a folder is a 'record_group'",
    "team": "a team is a 'department' or a 'record_group'",
}


def _entity_types_note(ignored: list[str]) -> str:
    hints = list(dict.fromkeys(_TYPE_HINTS[t] for t in ignored if t in _TYPE_HINTS))
    return (
        f"Not entity types, so not searched as such: {', '.join(ignored)}."
        + (f" {'; '.join(hints)[:1].upper()}{'; '.join(hints)[1:]}." if hints else "")
        + " Omit entity_types to search every type."
    )


@dataclass(frozen=True)
class _OtherTypes:
    """What the search of other types found, when a type filter matched no name.
    ``incomplete``: its deadline left matches unchecked. ``failed``: it could not run;
    ``compared``: whether the filtered names were compared before it failed."""

    hits: list[EntityHit] = field(default_factory=list)
    incomplete: bool = False
    failed: bool = False
    compared: bool = True
    cut: list[EntityHit] = field(default_factory=list)


async def _other_type_matches(
    store: "EntityVectorStore",
    graph: "IGraphDBProvider",
    context: EntityAccessContext,
    query: str,
    hits: list[EntityHit],
    *,
    requested_types: list[str],
    top_k: int,
    include_named: bool,
    allowed_types: frozenset[str],
) -> _OtherTypes:
    """Entities of other types whose names match ``query``, when none of ``hits``
    (a search narrowed to some types) does. A model guesses the type of a name
    it has never seen ("SAAS Launch" as a project when it is an epic), and the
    narrowed search then returns its nearest, unrelated entities as if they
    matched: its scores are rank fused, so only the cosine of a name to the
    query says whether it matches. Every entity returned passed the access
    check.

    The search is of the types not asked for, so requested types cannot take its
    candidate slots, and reads ``TITLE_SEARCH_TOP_K`` candidates before names are
    compared, as the record-title lookup does, so a match ranked just past the few
    results shown is still found. It gets the entity search's own budget
    (``SEARCH_DEADLINE_SECONDS``), so it cannot hold the filtered answer back for
    longer than one more search. A deadline or a failure is reported, not read as
    "nothing else matched": the narrowed answer is exactly the one the model would
    otherwise take as complete."""
    try:
        return await asyncio.wait_for(
            _search_other_types(
                store, graph, context, query, hits,
                requested_types=requested_types, top_k=top_k, include_named=include_named,
                allowed_types=allowed_types,
            ),
            timeout=SEARCH_DEADLINE_SECONDS,
        )
    except TimeoutError:
        return _OtherTypes(incomplete=True)


async def _search_other_types(
    store: "EntityVectorStore",
    graph: "IGraphDBProvider",
    context: EntityAccessContext,
    query: str,
    hits: list[EntityHit],
    *,
    requested_types: list[str],
    top_k: int,
    include_named: bool,
    allowed_types: frozenset[str],
) -> _OtherTypes:
    try:
        cosines = await store.dense_similarities(query, [h.name for h in hits]) if hits else []
    except Exception:
        logger.warning("search_entities: the names returned could not be compared", exc_info=True)
        return _OtherTypes(failed=True, compared=False)
    if any(c >= MIN_TITLE_COSINE for c in cosines):
        return _OtherTypes()
    other_types = sorted(
        (allowed_types & SEARCHABLE_ENTITY_TYPES) - set(requested_types) - (set() if include_named else {NAMED_ENTITY_TYPE})
    )
    if not other_types:
        return _OtherTypes()
    try:
        wider = await search_entities_for_user(
            store, graph, context, query, entity_types=other_types,
            top_k=max(top_k, TITLE_SEARCH_TOP_K), include_named=include_named, allowed_types=allowed_types,
        )
        shown = {(h.entity_type, h.entity_id) for h in hits}
        candidates = [h for h in wider if (h.entity_type, h.entity_id) not in shown]
        # The wider search's own cut is compared in the same batch, after its candidates, so a
        # match ranked past them still counts as left out.
        wider_cut = wider.cut if isinstance(wider, EntitySearchHits) else []
        candidates += [h for h in wider_cut if (h.entity_type, h.entity_id) not in shown][:_MAX_COMPARED_CUT]
        names_cosines = await store.dense_similarities(query, [h.name for h in candidates])
    except EntitySearchTimedOut:
        return _OtherTypes(incomplete=True)
    except Exception:
        logger.warning("search_entities: the search of other entity types failed", exc_info=True)
        return _OtherTypes(failed=True)
    matched = [h for h, c in zip(candidates, names_cosines) if c >= MIN_TITLE_COSINE]
    return _OtherTypes(
        matched[:top_k], incomplete=isinstance(wider, EntitySearchHits) and wider.incomplete, cut=matched[top_k:],
    )


async def _no_other_types() -> _OtherTypes:
    return _OtherTypes()


def _show(
    state: "ChatState", context: EntityAccessContext, hits: list[EntityHit], *, with_kind: bool,
    details: dict[str, dict[str, Any]] | None = None,
    count_unnamed: bool = False,
) -> list[dict[str, Any]]:
    """Render ``hits`` for the agent and remember what it was shown, so later
    calls can resolve the entity ids and the record ids it may cite."""
    remember_entities(
        state,
        [
            {
                "entityId": entity_id, "entityType": h.entity_type, "name": h.name,
                "filterName": h.graph_filter_name,
            }
            for h in hits for entity_id in h.ids
        ],
    )
    shortener = get_record_id_shortener_if_enabled(state)
    results, shown_record_ids, apps_named_alone = _render_hits(
        hits, context, shortener, with_kind=with_kind, details=details, count_unnamed=count_unnamed,
    )
    # A name is known from a record behind it, shown beside it or not: whoever can open that one can read it there.
    note_shown(
        records=filter(None, map(_known_from, hits)),
        nodes=[hit.entity_id for hit in hits if hit.entity_type == RECORD_GROUP_ENTITY_TYPE],
    )
    names = {h.entity_id: h.name for h in hits}
    names.update(
        (r["_key"], r.get("recordName") or "") for h in hits for r in h.records if r.get("_key")
    )
    remember_record_ids(state, shown_record_ids, names=names)
    note_named(state, nodes=apps_named_alone)
    _name_sources(state, hits)
    shown = set(shown_record_ids)
    note_retrieved_by(state, "entity", graph_record_refs(
        row for hit in hits for row in hit.records if row.get("_key") in shown
    ))
    return results


def _name_sources(state: "ChatState", hits: list[EntityHit]) -> None:
    """Name the records the entities were found in, those the result does not list included: who can open them can read
    the entities' names. A container found with no record is named itself; anything else has no source to name."""
    for hit in hits:
        ids = [str(r["_key"]) for r in hit.records if r.get("_key")] or list(hit.named_by)
        if hit.entity_type in (RECORD_ENTITY_TYPE, RECORD_GROUP_ENTITY_TYPE):
            # The hit's own name is shown: a group's readers are not all its records' readers.
            ids.append(hit.entity_id)
        if ids:
            remember_named(state, ids)
        else:
            note_unnamed(state)


def _error(message: str, *, retryable: bool = False) -> str:
    """``retryable``: the search could not run (not a bad request), so an API caller is told to try again, not to fix its request."""
    return json.dumps({"status": "error", "message": message, **({"retryable": True} if retryable else {})})


def _search_failure(exc: EntityAccessError) -> str:
    """What to say of a search that could not run. An embedding provider's refusal of the query is named, as a content
    search names it: "try again" at once meets the same limit. The vector store's own is not the provider's."""
    from app.modules.retrieval.retrieval_service import (
        EMBEDDING_OUT_OF_CREDIT_MESSAGE,
        EMBEDDING_RATE_LIMITED_MESSAGE,
    )

    cause = exc.__cause__
    if cause is not None and is_query_embedding_failure(cause):
        if is_quota_exhausted(cause):
            return EMBEDDING_OUT_OF_CREDIT_MESSAGE
        if classify_error(cause) == "rate_limited":
            return EMBEDDING_RATE_LIMITED_MESSAGE
    return "Entity search failed — try again."


async def execute_search_entities(
    state: "ChatState",
    query: str | None,
    entity_types: list[str] | None = None,
    top_k: int | None = _DEFAULT_TOP_K,
    named_entity_kinds: list[str] | None = None,
    *,
    queries: list[str] | None = None,
    entity_search_offered: bool = False,
) -> tuple[bool, str]:
    """Returns ``(success, json)``. A failure to resolve access or run the
    search is reported as a failed call, never as "no matching entities".

    ``entity_search_offered`` (``search_by_entities`` is granted, see
    ``entity_search_surface``): ``queries`` looks up several names in one call,
    concurrently, as ``{"status", "queries": [{"query", "results" | "message"}]}``
    with each query echoed, a single ``query`` keeping the one-search shape;
    named-entity kinds this search cannot serve are explained in ``kindNotes``
    and never widen it; and hits carry their named-entity kind."""
    if entity_search_offered:
        many = [q.strip() for q in (queries or []) if isinstance(q, str) and q.strip()]
        if many:
            asked = list(dict.fromkeys([*([query.strip()] if query and query.strip() else []), *many]))
            return await _search_many(state, asked, entity_types, top_k, named_entity_kinds)
    if not query or not query.strip():
        return False, _error("No query provided")
    if not state:
        return False, _error("Tool state not initialized")

    entity_vector_store = state.get("entity_vector_store")
    graph_provider = state.get("graph_provider")
    if not entity_vector_store or not graph_provider:
        return False, _error("Entity search is not available in this deployment", retryable=True)
    policy = knowledge_graph_policy_in(state)
    if not policy.entity_tools:
        return False, _error(ENTITY_SEARCH_DISABLED_MSG)
    searchable = policy.entity_types

    requested = [str(t).strip().lower() for t in (entity_types or []) if str(t).strip()]
    # A kind a domain pack declares is records or record groups, not an entity
    # type of its own: the policy names the org's kinds, and the search maps
    # them per app.
    declared = frozenset(policy.entity_kinds)
    custom_kinds = [t for t in dict.fromkeys(requested) if t in declared] if (
        {RECORD_ENTITY_TYPE, RECORD_GROUP_ENTITY_TYPE} & searchable
    ) else []
    requested = [t for t in requested if t not in declared]
    kinds = [str(k).strip().lower() for k in (named_entity_kinds or []) if str(k).strip()]
    # A kind put in entity_types ("organization") was ignored, leaving only the
    # other types searched; it is a named-entity kind. One that is also an
    # entity type this request searches ("person" with people and companies on) stays one too, so it is
    # searched with extraction off. Beside an explicit named_entity such a type means only the type: it must
    # not narrow named_entity to its kind.
    named_asked = "named_entity" in requested
    kinds = list(dict.fromkeys([
        *kinds, *(t for t in requested if t in _ENTITY_KIND_NAMES and not (named_asked and t in searchable)),
    ]))
    requested = [t for t in requested if t not in _ENTITY_KIND_NAMES or t in searchable]
    kind_notes: list[str] = []
    asked_kinds = bool(kinds)
    if entity_search_offered:
        kinds, kind_notes = _searchable_kinds(kinds)
    enabled = policy.named_entities
    if not enabled:
        wanted_named = asked_kinds or "named_entity" in requested
        requested = [t for t in requested if t != "named_entity"]
        kinds = []
        kind_notes = []
        # An empty type list means "every type"; never let the flag turn a
        # named-entity search into that.
        if wanted_named and not requested and not custom_kinds:
            return False, _error(NAMED_ENTITIES_DISABLED_MSG)
    elif asked_kinds and not kinds:
        # Only kinds this search cannot serve: an empty kind list would widen
        # the named-entity part to every kind, so it is left out, and the other
        # entity types asked for are still searched.
        requested = [t for t in requested if t != "named_entity"]
        if not requested and not custom_kinds:
            return True, json.dumps({
                "status": "success", "message": "No accessible entities matched", "results": [],
                "kindNotes": kind_notes,
            })
    elif kinds and "named_entity" not in requested:
        requested.append("named_entity")
    valid_types = [t for t in dict.fromkeys(requested) if t in searchable]
    if requested and not valid_types and not custom_kinds:
        supported = ", ".join(sorted(searchable | declared))
        return False, _error(
            f"Unsupported entity_types {requested}; supported: {supported}. {_entity_types_note(requested)}"
        )

    bounded_top_k = max(
        1, min(top_k if top_k is not None else _DEFAULT_TOP_K, _MAX_TOP_K)
    )
    try:
        # The turn's dates hold every record a hit or a preview shows, in the store's query.
        context = await load_entity_access_context(state, turn_dates=True)
        search_deadline = time.monotonic() + SEARCH_DEADLINE_SECONDS
        hits = await search_entities_for_user(
            entity_vector_store,
            graph_provider,
            context,
            query,
            entity_types=valid_types or None,
            kinds=_with_related_kinds(kinds) or None,
            custom_kinds=custom_kinds or None,
            top_k=bounded_top_k,
            allowed_types=searchable,
        )
    except EntitySearchTimedOut:
        logger.warning("search_entities timed out", exc_info=True)
        return False, _error(
            "Entity search timed out before it could confirm which matches you can access — "
            "this is not an empty result. Try again, or use knowledgegraph__search.",
            retryable=True,
        )
    except EntityAccessError as exc:
        logger.warning(
            "search_entities failed",
            extra={"error_type": type(exc).__name__, "cause_type": innermost_type(exc)},
        )
        return False, _error(_search_failure(exc), retryable=True)

    nameable = nameable_source_ids(state)
    hits, unlisted = _listable_hits(hits, nameable)
    choice = get_chat_extension().hit_choice(state)

    async def wider(hit: EntityHit) -> EntityHit:
        return await with_more_records(graph_provider, context, hit)

    if choice is not None:
        hits = await _chosen(choice, hits, wider)
    ignored = sorted(set(requested) - searchable)
    others, cut = await asyncio.gather(
        _other_type_matches(
            entity_vector_store, graph_provider, context, query, hits,
            requested_types=valid_types, top_k=bounded_top_k, allowed_types=searchable,
            # Named entities were asked for only by kinds this search cannot serve: searching every
            # kind now would answer the request the kind note just declined.
            include_named=enabled and not (asked_kinds and not kinds),
        ) if valid_types else _no_other_types(),
        _matching_cut(entity_vector_store, query, hits, search_deadline=search_deadline),
    )
    # Matches of other types are listed by the same rule as the hits.
    other_hits, other_unlisted = _listable_hits(others.hits, nameable)
    if choice is not None:
        other_hits = await _chosen(choice, other_hits, None if hits else wider)
    unlisted += other_unlisted

    payload: dict[str, Any] = {"status": "success"}
    if hits:
        payload["results"] = _show(state, context, hits, with_kind=entity_search_offered,
                                   details=await _kind_details(state, graph_provider, context, hits, nameable),
                                   count_unnamed=nameable is not None)
    else:
        payload["results"] = []
        # Entities left out as unnamed sources are not "no match": the note below says so instead.
        if not unlisted:
            # With matches of other types, only the types asked for came up empty.
            payload["message"] = (
                "No accessible entities of the types asked for matched" if other_hits else "No accessible entities matched"
            )
        if note := limited_scope_note(context):
            payload["scopeNote"] = note
    if other_hits:
        payload["otherTypeMatches"] = _show(
            state, context, other_hits, with_kind=entity_search_offered, count_unnamed=nameable is not None,
        )
        payload["otherTypeNote"] = _other_types_note(query, valid_types)
    elif others.failed:
        payload["otherTypeNote"] = _other_types_failed_note(query, valid_types, compared=others.compared)
    if unlisted:
        payload["note"] = unnamed_sources_note(unlisted)
    if ignored:
        payload["ignoredEntityTypes"] = ignored
        payload["entityTypesNote"] = _entity_types_note(ignored)
    if kind_notes:
        payload["kindNotes"] = kind_notes
    _mark_incomplete(payload, hits, others_incomplete=others.incomplete)
    _mark_more(payload, [*cut, *others.cut], say_how_many=choice is None)
    if note := dates_note(context):
        payload["datesNote"] = note
    if note := choice_note(choice).strip():
        payload["choiceNote"] = note
    return True, json.dumps(payload)


def _listable_hits(hits: list[EntityHit], nameable: frozenset[str] | None) -> tuple[list[EntityHit], int]:
    """The hits a run may list, and how many it leaves out. A collection is a record group, and a group's hit carries
    its name and id: when the run may name only some sources (`nameable_source_ids`), a group is listed only when it
    is one of them or every record it shows is in one. Any other may be a collection the run doesn't name."""
    if nameable is None:
        return hits, 0
    listed = [
        hit for hit in hits
        if hit.entity_type != RECORD_GROUP_ENTITY_TYPE
        or hit.entity_id in nameable
        or (hit.records and all(r.get("connectorId") in nameable for r in hit.records))
    ]
    left_out = len(hits) - len(listed)
    if isinstance(hits, EntitySearchHits):
        listed = EntitySearchHits(listed, incomplete=hits.timed_out, preparing=hits.preparing, cut=hits.cut)
    return listed, left_out


async def _chosen(
    choice: "HitChoice", hits: list[EntityHit], wider: "Callable[[EntityHit], Awaitable[EntityHit]] | None" = None,
) -> list[EntityHit]:
    """The hits the chat extension's choice shows, each with those of its records that may be shown. A person or a topic is listed
    with its newest records: one of them that may not be shown is no reason to leave the person out. The first hit is the
    best match, and decides by the records its name can be read in: by more of them than are listed (``wider``), because
    a person's newest few are often their own."""
    if not hits:
        return hits
    kept = copy.copy(hits)  # with what the search said about itself (`EntitySearchHits`)
    if wider is not None and choice.chooses:
        kept[0] = await wider(hits[0])
    await choice.beside(_named_in(kept[0]))
    held = await choice.beside({i for hit in kept for i in _named_in(hit) | _records_of(hit)})
    if held is None:
        return hits
    kept[:] = [
        dataclasses.replace(
            hit, records=[r for r in hit.records if str(r.get("_key") or "") in held][:PREVIEW_RECORD_COUNT],
            named_by=tuple(i for i in hit.named_by if i in held),
        )
        for hit in kept if _named_in(hit) & held or not _named_in(hit)
    ]
    return kept


def _records_of(hit: EntityHit) -> set[str]:
    return {str(r["_key"]) for r in hit.records if r.get("_key")}


def _named_in(hit: EntityHit) -> set[str]:
    """Where a hit's name can be read, any of these being enough: a record or a group of them itself, else the records that
    spell it so, else any behind it."""
    if hit.entity_type in (RECORD_ENTITY_TYPE, RECORD_GROUP_ENTITY_TYPE):
        return {hit.entity_id}
    return set(hit.named_by) or _records_of(hit)


def _known_from(hit: EntityHit) -> str:
    """One of the records a hit's name can be read in, for the answer's label; empty for a group of records, which the
    label names itself."""
    if hit.entity_type in (RECORD_ENTITY_TYPE, RECORD_GROUP_ENTITY_TYPE):
        return hit.entity_id if hit.entity_type == RECORD_ENTITY_TYPE else ""
    return next(iter(hit.named_by), "") or next((str(r["_key"]) for r in hit.records if r.get("_key")), "")


async def _search_many(
    state: "ChatState",
    queries: list[str],
    entity_types: list[str] | None,
    top_k: int | None,
    named_entity_kinds: list[str] | None,
) -> tuple[bool, str]:
    asked = queries[:MAX_QUERIES]
    raw = await asyncio.gather(*(
        execute_search_entities(state, q, entity_types, top_k, named_entity_kinds, entity_search_offered=True)
        for q in asked
    ), return_exceptions=True)
    answers: list[tuple[bool, str]] = []
    for q, answer in zip(asked, raw):
        if isinstance(answer, Exception):
            # One query failing must not lose the others' results.
            logger.warning("search_entities: a query of %d characters failed (%s)", len(q), type(answer).__name__)
            answers.append((False, _error("Entity search failed — try again.")))
        elif isinstance(answer, BaseException):
            raise answer
        else:
            answers.append(answer)
    grouped: list[dict[str, Any]] = []
    for q, (ok, text) in zip(asked, answers):
        payload = json.loads(text)
        entry: dict[str, Any] = {"query": q}
        if ok:
            entry.update({k: v for k, v in payload.items() if k != "status"})
        else:
            entry["error"] = payload.get("message", "Entity search failed")
        grouped.append(entry)
    if not any(ok for ok, _ in answers):
        return False, json.dumps({"status": "error", "message": grouped[0].get("error"), "queries": grouped})
    result: dict[str, Any] = {"status": "success", "queries": grouped}
    if len(queries) > MAX_QUERIES:
        result["note"] = f"Only the first {MAX_QUERIES} queries were searched."
    return True, json.dumps(result)


def _with_related_kinds(kinds: list[str]) -> list[str]:
    """``kinds`` and the kinds the extractor files the same names under, so a
    product filed as its company is still found."""
    widened: list[str] = []
    for value in kinds:
        try:
            family = kind_family(EntityKind(value))
        except ValueError:
            family = ()
        widened.extend([value, *(kind.value for kind in family if kind in VECTOR_KINDS)])
    return list(dict.fromkeys(widened))


def _searchable_kinds(requested: list[str]) -> tuple[list[str], list[str]]:
    """Kinds the entity vector search can filter on, and a note per kind it
    cannot: people and addresses are never embedded, values are not entities,
    and anything else is not a kind."""
    kinds: list[str] = []
    notes: list[str] = []
    for value in requested:
        try:
            kind = EntityKind(value)
        except ValueError:
            notes.append(f"'{value}' is not a named-entity kind and was ignored.")
            continue
        if kind in VECTOR_KINDS:
            kinds.append(value)
        elif kind in VALUE_KINDS:
            notes.append(f"'{value}' values are found with knowledgegraph__find_records_by_value.")
        else:
            notes.append(
                f"'{value}' entities are not in this search; look them up by name with "
                "knowledgegraph__search_by_entities."
            )
    return kinds, notes


_LEAD_EDGE = EntityRelations.LEAD_BY.value


async def _kind_details(
    state: "ChatState", graph_provider: "IGraphDBProvider", context: EntityAccessContext, hits: list[EntityHit],
    nameable: frozenset[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """What tells kind hits of one name apart, by entity id: state category, status,
    health, lead, last activity and container, read for the kept record hits
    only (already admitted, at most ``_MAX_TOP_K``) in one rows call. The
    container is named only when the access check admits it and the run may name
    it, by the rule ``_listable_hits`` lists a group by (``nameable``: the group or
    the record's source is one the run names); otherwise it is left out, never
    named. A failed read leaves the hits as found."""
    ids = [h.entity_id for h in hits if h.custom_kind and h.entity_type == RECORD_ENTITY_TYPE][:_MAX_TOP_K]
    # A store that cannot serve the rows read keeps the hits as found, without a warning on every search.
    if not ids or not graph_provider.serves("get_record_query_rows"):
        return {}
    try:
        proof = await admit(graph_provider, context, ids)
        rows = await graph_provider.get_record_query_rows(
            context.org_id, admitted=proof, pushdown={},
        ) if proof.ids else []
        container_ids = sorted({str(r["recordGroupId"]) for r in rows or [] if r.get("recordGroupId")})
        admitted = await admitted_node_ids(graph_provider, context, container_ids) if container_ids else frozenset()
        groups = await graph_provider.get_nodes_by_field_in(
            CollectionNames.RECORD_GROUPS.value, "id", sorted(admitted),
            return_fields=["id", "groupName", "name"], raise_on_error=True,
        ) if admitted else []
    except Exception:
        logger.warning("search_entities: kind details unavailable org=%s ids=%d", context.org_id, len(ids),
                       exc_info=True)
        return {}
    container_names = {
        str(g.get("id") or g.get("_key")): name
        for g in groups or [] if (name := g.get("groupName") or g.get("name"))
    }
    details: dict[str, dict[str, Any]] = {}
    containers: set[str] = set()
    for row in rows or []:
        typed = row.get("ticket") or row.get("project") or row.get("pullRequest") or {}
        project = row.get("project") or {}
        lead = project.get("leadName") or next(
            (p.get("name") for p in row.get("people") or [] if p.get("role") == _LEAD_EDGE and p.get("name")), None,
        )
        detail = {
            "stateCategory": typed.get("stateCategory"),
            "status": typed.get("status"),
            "health": project.get("health"),
            "lead": lead,
            "updated": _compact_date(row.get("updatedAt")),
            "container": container_names.get(str(row.get("recordGroupId") or ""))
            if _may_name_container(row, nameable) else None,
        }
        if detail["container"]:
            containers.add(str(row["recordGroupId"]))
        details[str(row.get("_key"))] = {k: v for k, v in detail.items() if v}
    # Who can open the record may not open its container: its name has a source of its own.
    remember_named(state, containers)
    return details


def _may_name_container(row: dict[str, Any], nameable: frozenset[str] | None) -> bool:
    if nameable is None:
        return True
    return str(row.get("recordGroupId") or "") in nameable or str(row.get("connectorId") or "") in nameable


def _render_hits(
    hits: list[EntityHit],
    context: EntityAccessContext,
    shortener: "RecordIdShortener | None",
    *,
    with_kind: bool = False,
    details: dict[str, dict[str, Any]] | None = None,
    count_unnamed: bool = False,
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """The rendered hits, the records they show, and the apps they name for records they don't show: those apps
    reach the model by name alone, so the label must list them. `count_unnamed`: the context names only the run's
    nameable sources, and each hit says in how many other sources its records are (`otherSources`)."""
    results: list[dict[str, Any]] = []
    shown_record_ids: list[str] = []
    # (app, record) for each record whose app an entity lists.
    named: list[tuple[str, str]] = []
    previews_left = _PREVIEW_ENTITY_COUNT
    for hit in hits:
        item: dict[str, Any] = {
            "entityId": hit.entity_id,
            "entityType": hit.entity_type,
            "name": _trunc(hit.name),
        }
        if len(hit.ids) > 1:
            # One person found as several nodes: any of the ids names them all.
            item["entityIds"] = list(hit.ids)
        if with_kind and hit.kind:
            item["kind"] = hit.kind
        apps = sorted({
            context.app_names[r["connectorId"]]
            for r in hit.records
            if r.get("connectorId") in context.app_names
        })
        if apps:
            item["apps"] = apps
        if hit.custom_kind:
            # Native: the source holds it as this kind (a domain pack's KindRule).
            item.update({"foundAs": hit.custom_kind, "origin": "native", **(details or {}).get(hit.entity_id, {})})
            if "apps" not in item and hit.custom_kind_app_id in context.app_names:
                item["apps"] = [context.app_names[hit.custom_kind_app_id]]
                named.append((hit.custom_kind_app_id, None))
        unnamed = {r["connectorId"] for r in hit.records if r.get("connectorId") and r["connectorId"] not in context.app_names}
        if count_unnamed and unnamed:
            item["otherSources"] = len(unnamed)
        if hit.entity_type == RECORD_ENTITY_TYPE:
            item["entityId"] = _short(hit.entity_id, shortener)
            if not hit.indexed:
                item["indexingStatus"] = hit.indexing_status
                item["note"] = not_indexed_note(hit.indexing_status, listing=True)
            shown_record_ids.append(hit.entity_id)
        elif previews_left > 0 and hit.records:
            previews_left -= 1
            item["records"] = [_preview_row(r, context, shortener) for r in hit.records]
            if hit.more_records:
                item["moreRecords"] = True
            shown_record_ids.extend(r["_key"] for r in hit.records if r.get("_key"))
        named.extend((r["connectorId"], r.get("_key")) for r in hit.records if r.get("connectorId") in context.app_names)
        results.append(item)
    shown = set(shown_record_ids)
    return results, shown_record_ids, sorted({app for app, key in named if key not in shown})


def _preview_row(
    row: dict[str, Any],
    context: EntityAccessContext,
    shortener: "RecordIdShortener | None",
) -> dict[str, Any]:
    preview: dict[str, Any] = {
        "recordId": _short(row["_key"], shortener),
        "name": _trunc(row.get("recordName") or row["_key"]),
    }
    # The schema's `type` is a string; a row stored without one leaves it out rather than null.
    if isinstance(row.get("recordType"), str) and row["recordType"]:
        preview["type"] = row["recordType"]
    app = context.app_names.get(row.get("connectorId"))
    if app:
        preview["app"] = app
    dated = RecordDates.from_graph(row).listing_date(row.get("updatedAtTimestamp"))
    if dated:
        preview[dated[0]] = _compact_date(dated[1])
    return preview


__all__ = ["execute_search_entities"]
