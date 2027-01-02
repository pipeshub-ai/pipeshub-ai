"""State shared between ``search_entities`` and the tools that consume its ids.

``search_entities`` (``ops/entity_discovery.py``) remembers what it returned
so later calls in the same request can use those ids without trusting the
model for anything but the id itself:

- ``search(entity_ids=[...])`` (``ops/search.py``) turns a department/
  category/topic/language id into the name-based ``filter_groups`` key
  ``get_accessible_virtual_record_ids`` understands, and a record-group or
  subcategory id into a permission-checked ``virtualRecordId`` allow-list.
- ``find_records_by_entity`` (``ops/entity_records.py``) reads the entity's
  type and display name, so the model can omit ``entity_type``.

Ids that were never returned by ``search_entities`` in this request have no
cache entry and are dropped (search) or require an explicit type (find).
"""
from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.location import LOCATION_GROUP_IDS_KEY
from app.agents.actions.knowledge_graph.ops.scope import derive_scope
from app.agents.actions.knowledge_graph.ops.turn_people import (
    turn_people_clauses,
    turn_people_scope,
)
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.agents.context.named_sources import nameable_source_ids
from app.modules.agents.qna.chat_state import remember_shown_nodes
from app.modules.demo_data.chat import excluded_app_ids
from app.modules.retrieval.entity_permissions import (
    ORGANIZATION_ENTITY_TYPE,
    PERSON_ENTITY_TYPE,
    RECORD_GROUP_ENTITY_TYPE,
    SEARCHABLE_ENTITY_TYPES,
    TAXONOMY_ENTITY_TYPES,
    EntityAccessContext,
    EntityAccessError,
    get_entity_access_context,
)
from app.modules.retrieval.selection_scope import SelectionTooLargeError
from app.modules.retrieval.turn_filters import (
    TURN_DATES_NOTE,
    token_user_id_of,
    turn_window,
    window_cursor,
)
from app.services.graph_db.interface.graph_db_provider import STRICT_SCOPE_FILTER_KEY
from app.utils.record_access import knowledge_user_id_of

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from app.modules.agents.qna.chat_state import ChatState

# EntityType value -> get_accessible_virtual_record_ids() filter key. Graph
# filters match entity *names*, never ids.
ENTITY_TYPE_TO_FILTER_KEY: dict[str, str] = {
    "category": "categories",
    "topic": "topics",
    "department": "departments",
    "language": "languages",
}

# Scoped through the permission-checked record resolver instead of a name
# filter: record groups, people and organisations have no filter key, and
# subcategory entities carry no level while the per-level subcategory
# filters do.
RECORD_SCOPED_ENTITY_TYPES: frozenset[str] = frozenset(
    {RECORD_GROUP_ENTITY_TYPE, PERSON_ENTITY_TYPE, ORGANIZATION_ENTITY_TYPE, "subcategory", "named_entity"}
)

ENTITY_ID_FILTER_KEY_CACHE_KEY = "_kg_entity_id_filter_key"
RECORD_SCOPED_ENTITY_CACHE_KEY = "_kg_record_scoped_entities"
ENTITY_INDEX_CACHE_KEY = "_kg_entity_index"

# Appended to an empty result when the turn is limited, so "nothing here" is
# not read as "nothing anywhere".
LIMITED_SCOPE_NOTE = (
    "Only the sources this conversation is limited to were searched; "
    "it may exist outside them."
)

# Said by every answer of a tool that did not read each source the user may open records in
# (``EntityAccessContext.leaves_out``). It names none.
SOURCES_LEFT_OUT_NOTE = "Not every source you can open records in was read, so this may be missing some."


def limited_scope_note(context: EntityAccessContext) -> str:
    """``LIMITED_SCOPE_NOTE`` when ``context`` is limited to part of its apps."""
    return LIMITED_SCOPE_NOTE if context.row_scopes else ""


def dates_note(context: EntityAccessContext) -> str:
    """``TURN_DATES_NOTE`` when the turn's dates hold ``context``."""
    return TURN_DATES_NOTE if context.time_range else ""


def reach_notes(context: EntityAccessContext) -> str:
    """What every answer read through ``context`` says about how far it reaches, one that found nothing and one that lists
    all it found alike: ``dates_note``, and ``SOURCES_LEFT_OUT_NOTE`` when a source was left out. It depends on the context
    alone, never on what was asked or found."""
    return " ".join(filter(None, (dates_note(context), SOURCES_LEFT_OUT_NOTE if context.leaves_out else "")))


def dated_cursor(cursor: str | None, context: EntityAccessContext) -> str | None:
    """The cursor to print for a page read under ``context``: under the turn's dates it names them, so the next call can
    tell a page of another window (an offset into a different set) from one of this."""
    return window_cursor(cursor, context.time_range)


async def load_entity_access_context(
    state: "ChatState", source_ids: "Sequence[str] | None" = None, *, turn_dates: bool = False,
) -> EntityAccessContext:
    """The entity access context for this run's scope, honouring
    ``strictScope``, the turn's selection or bound, and switched-off demo apps
    as content search does. Every app the turn touches is a source; a
    selection or bound that covers one only in part limits its records.
    ``source_ids`` replaces the apps and collections taken from the turn, for
    a search the model narrowed to some of them. The turn's people
    (``turn_people``) limit its records as well. The access is read for each
    tool call, never kept in ``state``.

    Its app names are only the sources the run may name (`nameable_source_ids`): an entity tool shows any other
    app without its name.

    ``turn_dates``: the turn's dates (``turn_window``) hold every record the context lists, counts or probes, in the
    store's own query. Only the tools that state them pass it; an undated turn reads exactly as without."""
    scope = derive_scope(state)
    filters = state.get("filters") or {}
    try:
        context = await get_entity_access_context(
            state.get("graph_provider"),
            org_id=state.get("org_id", ""),
            user_id=knowledge_user_id_of(state),
            source_ids=list(source_ids) if source_ids else [*scope.app_ids, *scope.kb_ids],
            strict=bool(filters.get(STRICT_SCOPE_FILTER_KEY)),
            exclude_app_ids=excluded_app_ids(state),
            filters=filters,
        )
    except SelectionTooLargeError as exc:
        # Fail closed: a limit too large to resolve never widens to its whole apps.
        raise EntityAccessError("The conversation's limit is too large to check") from exc
    try:
        # The turn's people hold here as one more row scope, so no entity tool lists, counts or names a record outside them.
        # The scope holds the records indexed by the time it was read, so an entity read can leave out a record by the
        # turn's people that is not indexed yet (person edges are written at sync), as a read without the filter might
        # show it. That only narrows. The tools that reach a record by id ask about such a record directly
        # (``ids_by_turn_people``).
        people = await turn_people_scope(state)
    except PermissionVerificationUnavailableError as exc:
        raise EntityAccessError("The conversation's people filter could not be checked") from exc
    if people is not None:
        context = replace(
            context, row_scopes=(*context.row_scopes, people),
            declared_limit=(*context.declared_limit, turn_people_clauses(state)),
        )
    context = replace(context, asked_by=token_user_id_of(state))
    window = turn_window(state) if turn_dates else None
    if window is not None:
        context = replace(context, time_range=window)
    nameable = nameable_source_ids(state)
    if nameable is None:
        return context
    return replace(context, app_names={k: v for k, v in context.app_names.items() if k in nameable})


def is_filterable_entity(entity_type: str | None, entity_name: str | None) -> bool:
    """Whether an entity id can scope ``search(entity_ids=[...])``."""
    if entity_type in RECORD_SCOPED_ENTITY_TYPES:
        return True
    return bool(ENTITY_TYPE_TO_FILTER_KEY.get(entity_type or "") and entity_name)


def remember_entities(state: dict[str, Any], entities: list[dict[str, Any]]) -> None:
    """Cache ``{entityId, entityType, name[, filterName]}`` dicts returned by
    ``search_entities`` for ``search(entity_ids)`` and ``find_records_by_entity``.

    ``name`` is what the user was shown; ``filterName``, when given, is the
    node's stored name, which the graph's name filters match."""
    id_to_key: dict[str, tuple[str, str]] = state.get(ENTITY_ID_FILTER_KEY_CACHE_KEY) or {}
    record_scoped: dict[str, str] = state.get(RECORD_SCOPED_ENTITY_CACHE_KEY) or {}
    index: dict[str, dict[str, str]] = state.get(ENTITY_INDEX_CACHE_KEY) or {}
    for entity in entities:
        entity_id = entity.get("entityId")
        entity_type = entity.get("entityType")
        if not entity_id or entity_type not in SEARCHABLE_ENTITY_TYPES:
            continue
        entity_name = entity.get("name") or ""
        index[entity_id] = {"type": entity_type, "name": entity_name}
        if entity_type in RECORD_SCOPED_ENTITY_TYPES:
            record_scoped[entity_id] = entity_type
            continue
        filter_key = ENTITY_TYPE_TO_FILTER_KEY.get(entity_type)
        filter_name = entity.get("filterName") or entity_name
        if filter_key and filter_name:
            id_to_key[entity_id] = (filter_key, filter_name)
    state[ENTITY_ID_FILTER_KEY_CACHE_KEY] = id_to_key
    state[RECORD_SCOPED_ENTITY_CACHE_KEY] = record_scoped
    state[ENTITY_INDEX_CACHE_KEY] = index


def remember_record_groups(state: dict[str, Any], group_ids: Sequence[str]) -> None:
    """Record groups the model was shown outside ``search_entities`` (by
    ``navigate``), so ``search(entity_ids)`` can scope to them.

    Only the record-scoped cache: the resolver still checks every record, and
    the entity index stays what ``search_entities`` found. A type an entity
    search already set is kept."""
    record_scoped: dict[str, str] = state.get(RECORD_SCOPED_ENTITY_CACHE_KEY) or {}
    for group_id in group_ids:
        if group_id:
            record_scoped.setdefault(group_id, RECORD_GROUP_ENTITY_TYPE)
    state[RECORD_SCOPED_ENTITY_CACHE_KEY] = record_scoped
    remember_shown_nodes(state, dict.fromkeys(group_ids, ""))


def remember_trail_groups(
    state: dict[str, Any], results: Iterable[Mapping[str, Any]], records: Mapping[str, Any],
) -> None:
    """``remember_record_groups`` for the record groups the Location trails of
    the rendered ``results`` showed. Read from the trail's own segments
    (``LOCATION_GROUP_IDS_KEY``), never its text: a group's name is not an id."""
    groups: list[str] = []
    for entry in results:
        record = records.get(entry.get("virtual_record_id") or "")
        if isinstance(record, dict):
            groups.extend(record.get(LOCATION_GROUP_IDS_KEY) or ())
    remember_record_groups(state, groups)


def merge_filter_groups(
    base: dict[str, list[str]],
    extra: dict[str, list[str]] | None,
) -> dict[str, list[str]]:
    """Union *extra*'s lists into *base* (new dict; *base* not mutated)."""
    merged = {k: list(v) for k, v in base.items()}
    if not extra:
        return merged
    for key, values in extra.items():
        if not values:
            continue
        existing = merged.setdefault(key, [])
        for value in values:
            if value not in existing:
                existing.append(value)
    return merged


__all__ = [
    "ENTITY_ID_FILTER_KEY_CACHE_KEY",
    "ENTITY_INDEX_CACHE_KEY",
    "ENTITY_TYPE_TO_FILTER_KEY",
    "RECORD_SCOPED_ENTITY_CACHE_KEY",
    "RECORD_SCOPED_ENTITY_TYPES",
    "SEARCHABLE_ENTITY_TYPES",
    "TAXONOMY_ENTITY_TYPES",
    "is_filterable_entity",
    "LIMITED_SCOPE_NOTE",
    "SOURCES_LEFT_OUT_NOTE",
    "dates_note",
    "limited_scope_note",
    "load_entity_access_context",
    "merge_filter_groups",
    "reach_notes",
    "remember_entities",
    "remember_record_groups",
]
