"""``find_records_by_entity`` operation — records connected to one entity
(taxonomy entity, record group, or a record title), limited to what the user
can access, newest first, paged by cursor.

Access is decided by ``app.modules.retrieval.entity_permissions``. An entity
the user cannot reach and an entity with no accessible records get the same
response, so the tool never confirms that inaccessible data exists.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import operator
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.listing_citations import cite_listed_records
from app.agents.actions.knowledge_graph.ops.entity_discovery import (
    NAMED_ENTITIES_DISABLED_MSG,
)
from app.agents.actions.knowledge_graph.ops.entity_filters import (
    ENTITY_INDEX_CACHE_KEY,
    limited_scope_note,
    load_entity_access_context,
    reach_notes,
)
from app.agents.actions.knowledge_graph.views import (
    CITE_NOTE,
    _compact_date,
    _read_hint,
    _short,
    _trunc,
)
from app.agents.agent_loop.knowledge_graph_policy import knowledge_graph_policy_in
from app.models.entities import shown_web_url
from app.models.source_dates import RecordDates
from app.modules.agents.chat_extension import get_chat_extension
from app.modules.agents.privacy.ledger import note_named, note_unnamed
from app.modules.agents.qna.chat_state import remember_record_ids
from app.modules.named_entities.domain.config import load_named_entity_config
from app.modules.named_entities.linking.candidates import alias_family
from app.modules.retrieval.context.hit_choice import choice_note, shown_records
from app.modules.retrieval.entity_permissions import (
    RECORD_GROUP_ENTITY_TYPE,
    SEARCH_DEADLINE_SECONDS,
    SEARCH_SCOPE_MAX_ENTITIES,
    SEARCH_SCOPE_MAX_RECORDS,
    SEARCH_SCOPE_MAX_SCAN,
    EntityAccessContext,
    EntityAccessError,
    EntityRecordPage,
    RecordCount,
    count_accessible_entity_records,
    first_readable_offsets,
    list_accessible_entity_records,
    readable_names,
)
from app.modules.retrieval.listing_cursor import ListingCursor
from app.modules.retrieval.provenance import graph_record_refs, note_retrieved_by
from app.utils.chat_helpers import (
    get_record_id_shortener_if_enabled,
    resolve_frontend_url,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.modules.agents.qna.chat_state import ChatState
    from app.utils.chat_helpers import RecordIdShortener

logger = logging.getLogger(__name__)

NAMED_ENTITY_TYPE = "named_entity"

_MAX_LIMIT = 50
_DEFAULT_LIMIT = 20
_MAX_READ_HINT_IDS = 8
# The alias note is optional, but its keyed reads (the nodes, their alias carriers,
# readable spellings) have no deadline of their own; a second above the alias probe's
# own deadline lets a slow probe still answer.
ALIAS_NOTE_SECONDS = SEARCH_DEADLINE_SECONDS + 1.0
NO_ACCESSIBLE_RECORDS_MSG = "No accessible records found for this entity."
NO_FURTHER_RECORDS_MSG = (
    "No further accessible records for this entity - the previous page was the last."
)
LOOKUP_FAILED_MSG = "Lookup failed — try again."
_NARROW_HINT = (
    "Narrow with record_types=[...], or search inside it with "
    "knowledgegraph__search(query=..., entity_ids=[...])."
)
_CAPPED_NOTE = (
    "This entity has more records than one listing can scan; these are the newest "
    "of a sample, and the listing can end before its last record. " + _NARROW_HINT
)


async def execute_find_records_by_entity(
    state: "ChatState",
    entity_id: str | None,
    entity_type: str | None = None,
    record_types: list[str] | None = None,
    limit: int = _DEFAULT_LIMIT,
    cursor: str | None = None,
) -> tuple[bool, str]:
    if not state:
        return False, "Knowledge graph tool state not initialized."
    raw_id = (entity_id or "").strip()
    if not raw_id:
        return False, "entity_id is required."
    if not state.get("graph_provider"):
        return False, "Graph provider not available."

    shortener = get_record_id_shortener_if_enabled(state)
    resolved_id = shortener.resolve(raw_id) if shortener is not None else raw_id
    indexed: dict[str, str] = (state.get(ENTITY_INDEX_CACHE_KEY) or {}).get(resolved_id) or {}
    resolved_type = (entity_type or "").strip().lower() or indexed.get("type")
    policy = knowledge_graph_policy_in(state)
    supported = ", ".join(sorted(policy.entity_types))
    if not resolved_type:
        return False, (
            "entity_type is required for an entity that search_entities did not return "
            f"in this turn — pass one of: {supported}."
        )
    if resolved_type == "named_entity" and not policy.named_entities:
        return False, NAMED_ENTITIES_DISABLED_MSG
    if not policy.allows(resolved_type):
        return False, f"Unsupported entity_type {resolved_type!r} — pass one of: {supported}."

    wanted_types = [str(t).strip().upper() for t in (record_types or []) if str(t).strip()] or None
    bounded_limit = min(max(1, limit or _DEFAULT_LIMIT), _MAX_LIMIT)
    try:
        # The turn's dates hold the listing, its total and the alias counts, in the store's query.
        context = await load_entity_access_context(state, turn_dates=True)
        cursors = ListingCursor.of_entity(
            state.get("config_service"), context,
            entity_id=resolved_id, entity_type=resolved_type, record_types=wanted_types,
        )
        page = await _first_readable_page(
            state, context, resolved_id, resolved_type, wanted_types, bounded_limit, await cursors.open(cursor),
            allowed_types=policy.entity_types,
        )
        next_cursor = await cursors.seal(page.next_offset)
    except ValueError as exc:
        return False, str(exc)
    except EntityAccessError:
        logger.warning("find_records_by_entity failed", exc_info=True)
        return False, LOOKUP_FAILED_MSG

    # Others who read the answer may not be able to open all that a total counts.
    choice = get_chat_extension().hit_choice(state)
    say_how_many = choice is None
    if not page.records:
        # One reply whatever the entity holds: an unknown id, one whose records are all
        # unreadable and one too large to scan to the end must not be told apart.
        # After a page of results, "none found" reads as "this entity is empty"
        # and contradicts what the caller was just shown; it depends only on the call.
        if cursor:
            return True, " ".join(filter(None, (NO_FURTHER_RECORDS_MSG, reach_notes(context))))
        empty = " ".join(filter(None, (NO_ACCESSIBLE_RECORDS_MSG, limited_scope_note(context), reach_notes(context))))
        note, _ = await _first_page_counts(
            state, context, resolved_id, resolved_type, wanted_types, page, say_how_many=say_how_many,
        )
        return True, empty + note

    page = replace(page, records=await shown_records(choice, page.records))
    record_ids = [r["_key"] for r in page.records if r.get("_key")]
    remember_record_ids(
        state, record_ids, names={r["_key"]: r.get("recordName") or "" for r in page.records if r.get("_key")},
    )
    note_retrieved_by(state, "entity", graph_record_refs(page.records))
    name = None
    if indexed.get("name") and indexed.get("type") == resolved_type:
        # Remembered from an earlier call: shown only as a record of this page spells it.
        name = (await readable_names(
            state["graph_provider"], context.org_id, {resolved_id: indexed["name"]}, {resolved_id: resolved_type}, record_ids,
        )).get(resolved_id)
    # Quoted outside the chat too, where "this topic" would point at nothing.
    said = f"{_preposition(resolved_type)} " + (f'{resolved_type} "{_trunc(name)}"' if name else f"a {resolved_type}")
    cite_refs = await cite_listed_records(
        state, state["graph_provider"], context.org_id,
        {r["_key"]: listing_facts(r, said) for r in page.records if r.get("_key")},
    )
    # The first page names the same entity's other nodes, so a count or listing covers them too.
    note, total = ("", None) if cursor else await _first_page_counts(
        state, context, resolved_id, resolved_type, wanted_types, page, say_how_many=say_how_many,
    )
    return True, note.strip() + ("\n" if note else "") + _render_page(
        page.records,
        context,
        entity_ref=raw_id,
        entity_type=resolved_type,
        entity_name=name,
        record_types=wanted_types,
        next_cursor=next_cursor,
        capped=page.capped,
        # Later pages carry no total: the first page stated it.
        shown=f"{len(page.records)} shown" if cursor or not say_how_many
        else _shown(len(page.records), total, wanted_types, left_out=context.leaves_out),
        shortener=shortener,
        cite_refs=cite_refs,
        frontend_url=await resolve_frontend_url(state.get("config_service")),
    ) + choice_note(choice)


async def _first_page_counts(
    state: "ChatState",
    context: EntityAccessContext,
    entity_id: str,
    entity_type: str,
    record_types: list[str] | None,
    page: EntityRecordPage,
    *,
    say_how_many: bool,
) -> tuple[str, RecordCount | None]:
    """The alias note and this entity's total. The note carries the family's total,
    each record counted once: the agent sees only totals, so it cannot remove overlap.
    Without ``say_how_many`` nothing is counted."""
    if not say_how_many:
        family = await _alias_family(state, context, entity_id, entity_type)
        return (_alias_note(family, None) if family else ""), None
    family, total = await asyncio.gather(
        _alias_family(state, context, entity_id, entity_type),
        _total(state, context, entity_id, entity_type, record_types, page),
    )
    if not family:
        return "", total
    together = None
    if total is not None:
        counts = await asyncio.gather(*(
            _count(state, context, node["id"], NAMED_ENTITY_TYPE, record_types) for node in family
        ))
        if all(c is not None for c in counts):
            together = functools.reduce(operator.or_, counts, total)
    return _alias_note(family, together, left_out=context.leaves_out), total


async def _alias_family(
    state: "ChatState", context: EntityAccessContext, entity_id: str, entity_type: str,
) -> list[dict[str, Any]]:
    """The same company or product's other nodes, under a learned short or full name;
    empty when it has none or alias linking is off."""
    if entity_type != NAMED_ENTITY_TYPE:
        return []
    try:
        family = await asyncio.wait_for(_linked_aliases(state, context, entity_id), timeout=ALIAS_NOTE_SECONDS)
    except TimeoutError:
        # Left out exactly as when there is no alias, so a slow lookup says nothing more.
        logger.warning(
            "find_records_by_entity: alias lookup timed out org=%s entity=%s after %.1fs",
            context.org_id, entity_id, ALIAS_NOTE_SECONDS,
        )
        return []
    except Exception:
        # Only a pointer to more records: the listing stands without it.
        logger.warning("find_records_by_entity: alias lookup failed", exc_info=True)
        return []
    # The reply names each of them, with or without a count.
    for node in family:
        if node.get("recordIds"):
            note_named(state, records=node["recordIds"])
        else:
            note_unnamed(state)
    return family


def _alias_note(family: list[dict[str, Any]], together: RecordCount | None, *, left_out: bool = False) -> str:
    """The call that lists each alias node, and how many readable records they are on together."""
    calls = "; ".join(
        f'{_trunc(node.get("name") or "")} ({node.get("kind")}): '
        f'knowledgegraph__find_records_by_entity(entity_id="{node["id"]}", entity_type="{NAMED_ENTITY_TYPE}")'
        for node in family
    )
    if together is None:
        how_many = "For a count, list them all and count each record_id once: a record can be under both."
    elif together.exact and left_out:
        how_many = f"Together with this entity they are on at least {together.count} readable record(s), each counted once."
    elif together.exact:
        how_many = (
            f"Together with this entity they are on {together.count} readable record(s), each counted once: "
            "use that for a count, not a sum of the listings' totals."
        )
    else:
        how_many = (
            f"Together with this entity they are on at least {together.count} readable record(s), each counted "
            "once (counting stopped early, so this is a minimum)."
        )
    return (
        f"\nThe same entity is also stored under a learned alias; list these too for every record: {calls}. "
        f"{how_many}"
    )


async def _linked_aliases(state: "ChatState", context: EntityAccessContext, entity_id: str) -> list[dict[str, Any]]:
    if not (await load_named_entity_config(state.get("config_service"))).link_aliases:
        return []
    return await alias_family(state["graph_provider"], context, entity_id)


async def _total(
    state: "ChatState",
    context: EntityAccessContext,
    entity_id: str,
    entity_type: str,
    record_types: list[str] | None,
    page: EntityRecordPage,
) -> RecordCount | None:
    """The entity's readable records in all; None when the count failed.

    Every candidate before the page's end is decided (unreadable ones before its
    first row, the probe jump included), so only the rest is counted."""
    # A capped page's end is the end of the provider's sample, not of the entity.
    shown = RecordCount(frozenset(str(r["_key"]) for r in page.records if r.get("_key")), exact=not page.capped)
    if page.next_offset is None:
        return shown
    rest = await _count(state, context, entity_id, entity_type, record_types, offset=page.next_offset)
    return None if rest is None else shown | rest


async def _count(
    state: "ChatState",
    context: EntityAccessContext,
    entity_id: str,
    entity_type: str,
    record_types: list[str] | None,
    offset: int = 0,
) -> RecordCount | None:
    try:
        return await count_accessible_entity_records(
            state["graph_provider"], context, entity_id=entity_id, entity_type=entity_type,
            record_types=record_types, offset=offset,
        )
    except Exception:
        # Only the total is lost: the listing stands without it.
        logger.warning("find_records_by_entity: count failed", exc_info=True)
        return None


def _continue_call(entity_ref: str, entity_type: str, record_types: list[str] | None, cursor: str) -> str:
    # The cursor is bound to the record types too, so the call repeats them.
    types = f"record_types={json.dumps(record_types, ensure_ascii=False)}, " if record_types else ""
    return (
        f"knowledgegraph__find_records_by_entity(entity_id={json.dumps(entity_ref, ensure_ascii=False)}, "
        f'entity_type="{entity_type}", {types}cursor="{cursor}")'
    )


async def _first_readable_page(
    state: "ChatState",
    context: EntityAccessContext,
    entity_id: str,
    entity_type: str,
    record_types: list[str] | None,
    limit: int,
    offset: int,
    *,
    allowed_types: frozenset[str],
) -> EntityRecordPage:
    """The listing's page; when its scan ran out before a readable record, the page
    from the next readable one the probe finds, else that empty page."""
    graph = state["graph_provider"]
    page = await list_accessible_entity_records(
        graph, context, entity_id=entity_id, entity_type=entity_type,
        record_types=record_types, limit=limit, offset=offset, allowed_types=allowed_types,
    )
    if page.records or page.next_offset is None:
        return page
    found = await first_readable_offsets(
        graph, context, [{"id": entity_id, "type": entity_type}],
        record_types=record_types, offset=page.next_offset,
    )
    start = found.get((entity_type, entity_id))
    if start is None:
        return EntityRecordPage(records=[], next_offset=None)
    return await list_accessible_entity_records(
        graph, context, entity_id=entity_id, entity_type=entity_type,
        record_types=record_types, limit=limit, offset=start, allowed_types=allowed_types,
    )


async def current_entity_name(
    state: "ChatState", context: EntityAccessContext, entity_id: str, entity_type: str, name: str,
    *, allowed_types: frozenset[str],
) -> str | None:
    """``name``, remembered from an earlier call, as it may be used now: ``readable_names`` over the newest records linking
    the entity that the user can open, so a topic or named entity takes their spelling and other types keep ``name``.
    None when the user can open no such record, or none spells it."""
    page = await _first_readable_page(
        state, context, entity_id, entity_type, None, _DEFAULT_LIMIT, 0, allowed_types=allowed_types,
    )
    record_ids = [r["_key"] for r in page.records if r.get("_key")]
    if not record_ids:
        return None
    return (await readable_names(
        state["graph_provider"], context.org_id, {entity_id: name}, {entity_id: entity_type}, record_ids,
    )).get(entity_id)


def _render_page(
    records: list[dict[str, Any]],
    context: EntityAccessContext,
    *,
    entity_ref: str,
    entity_type: str,
    entity_name: str | None,
    record_types: list[str] | None,
    next_cursor: str | None,
    capped: bool = False,
    shown: str,
    shortener: "RecordIdShortener | None",
    frontend_url: str | None = None,
    cite_refs: "Mapping[str, str] | None" = None,
) -> str:
    cite_refs = cite_refs or {}
    subject = f'{entity_type} "{_trunc(entity_name)}"' if entity_name else f"this {entity_type}"
    order = "newest of a sample" if capped else "newest first"
    lines = [f"Records {_preposition(entity_type)} {subject}, {order} ({shown}):"]
    lines.extend(cite_note(records, cite_refs))
    lines.extend(
        record_line(record, context, shortener, frontend_url, cite=cite_refs.get(record["_key"])) for record in records
    )
    lines.append("")
    if next_cursor is not None:
        lines.append(f"More records may exist: {_continue_call(entity_ref, entity_type, record_types, next_cursor)}")
    if capped:
        lines.append(_CAPPED_NOTE)
    if note := reach_notes(context):
        lines.append(note)
    if record_ids := [r["_key"] for r in records[:_MAX_READ_HINT_IDS]]:
        lines.append(
            f"Next: {_read_hint(record_ids, shortener)}, or knowledgegraph__navigate(node_id=...) "
            "to see where a record sits."
        )
    return "\n".join(lines)


def _shown(shown: int, total: RecordCount | None, record_types: list[str] | None, *, left_out: bool = False) -> str:
    if total is None:
        return f"{shown} shown; total not available this time - page to the end to count, never report the page size as the total"
    kind = f"{'/'.join(record_types)} " if record_types else ""
    if total.exact:
        return (f"{shown} shown; at least {total.count} readable {kind}record(s)" if left_out
                else f"{shown} shown of {total.count} readable {kind}record(s) in all")
    return (
        f"{shown} shown; at least {total.count} readable {kind}record(s) - counting stopped "
        "before the last one, so this is a minimum, not the total"
    )


def _preposition(entity_type: str) -> str:
    return "in" if entity_type == RECORD_GROUP_ENTITY_TYPE else "connected to"


def _listing_date(record: dict[str, Any]) -> tuple[str, int] | None:
    return RecordDates.from_graph(record).listing_date(record.get("updatedAtTimestamp"))


def listing_facts(record: dict[str, Any], stated: str) -> str:
    """What an entity listing states about one record, as a citation of it quotes:
    the listing's own words and the date its row shows, never the record's content."""
    dated = _listing_date(record)
    return " · ".join(part for part in (stated, f"{dated[0]} {_compact_date(dated[1])}" if dated else "") if part)


def cite_note(records: list[dict[str, Any]], cite_refs: "Mapping[str, str]") -> list[str]:
    """The line telling the model how to cite a row, when any row can be cited."""
    cited = [cite_refs[r["_key"]] for r in records if r.get("_key") in cite_refs]
    return [CITE_NOTE.format(ref=cited[0])] if cited else []


def record_line(
    record: dict[str, Any],
    context: EntityAccessContext,
    shortener: "RecordIdShortener | None",
    frontend_url: str | None,
    cite: str | None = None,
) -> str:
    """One listed record: type, name, id, its Citation ID when it has one, app, date and url."""
    parts = [
        f"- [{record.get('recordType') or 'RECORD'}] {_trunc(record.get('recordName') or record['_key'])}",
        f"record_id={_short(record['_key'], shortener)}",
    ]
    if cite:
        parts.append(f"cite={cite}")
    app = context.app_names.get(record.get("connectorId"))
    if app:
        parts.append(f"app: {app}")
    dated = _listing_date(record)
    if dated:
        parts.append(f"{dated[0]}: {_compact_date(dated[1])}")
    url = shown_web_url(record.get("webUrl"), record.get("hideWeburl"), record.get("connectorName"),
                        record.get("_key") or record.get("id"), frontend_url, connector_id=record.get("connectorId"))
    if url:
        parts.append(f"url={url}")
    return " | ".join(parts)


@dataclass(frozen=True)
class EntitySearchScope:
    """``truncated`` means some connected records were never checked (a cap
    or the scan budget was hit), so an empty or small scope is not the whole
    answer. ``entities_skipped`` counts requested entities past
    ``SEARCH_SCOPE_MAX_ENTITIES`` that did not scope the search at all. ``left_out``:
    not every source was read for them (``EntityAccessContext.leaves_out``)."""

    virtual_ids: list[str]
    truncated: bool
    entities_skipped: int = 0
    left_out: bool = False


async def resolve_entity_virtual_ids(
    state: "ChatState", entities: list[tuple[str, str]],
) -> EntitySearchScope:
    """Deduplicated ``virtualRecordId``s of the accessible records connected to
    each ``(entity_id, entity_type)`` of a type the request's policy allows, used
    to scope ``search(entity_ids=[...])``.
    Bounded per call; raises ``EntityAccessError`` on failure so search never
    silently widens to an unscoped query. The turn's dates hold the records listed, so its newest records outside them
    never fill the scope before the ones inside."""
    context = await load_entity_access_context(state, turn_dates=True)
    graph_provider = state["graph_provider"]
    allowed_types = knowledge_graph_policy_in(state).scope_types
    seen: set[str] = set()
    virtual_ids: list[str] = []
    unique = [entity for entity in dict.fromkeys(entities) if entity[1] in allowed_types]
    entities_skipped = max(0, len(unique) - SEARCH_SCOPE_MAX_ENTITIES)
    truncated = False
    for entity_id, entity_type in unique[:SEARCH_SCOPE_MAX_ENTITIES]:
        remaining = SEARCH_SCOPE_MAX_RECORDS - len(virtual_ids)
        if remaining <= 0:
            truncated = True
            break
        page = await list_accessible_entity_records(
            graph_provider,
            context,
            entity_id=entity_id,
            entity_type=entity_type,
            limit=remaining,
            max_scan=SEARCH_SCOPE_MAX_SCAN,
        )
        truncated = truncated or page.next_offset is not None or page.capped
        for record in page.records:
            virtual_id = record.get("virtualRecordId")
            if virtual_id and virtual_id not in seen:
                seen.add(virtual_id)
                virtual_ids.append(virtual_id)
    return EntitySearchScope(
        virtual_ids=virtual_ids, truncated=truncated, entities_skipped=entities_skipped, left_out=context.leaves_out,
    )


__all__ = [
    "LOOKUP_FAILED_MSG",
    "NO_ACCESSIBLE_RECORDS_MSG",
    "NO_FURTHER_RECORDS_MSG",
    "execute_find_records_by_entity",
    "EntitySearchScope",
    "record_line",
    "resolve_entity_virtual_ids",
]
