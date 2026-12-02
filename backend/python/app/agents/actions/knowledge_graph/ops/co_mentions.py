"""``find_co_mentioned_entities``: the named entities mentioned in the records that
mention an entity, with how many of them, counted only over records the user can read.

The entity may be of any searchable type (a named entity, an organisation, a record
group, a topic ...): its records are reached through that type's own edges.

The readable records come first, from the same access-checked listing as
``find_records_by_entity``; the mentions are read from those records only, and every
name is spelled as those records spell it. So nothing about a record the user cannot
read (its names, or that it exists) reaches the reply.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.ops.entity_discovery import (
    _named_entities_enabled,
)
from app.agents.actions.knowledge_graph.ops.entity_filters import (
    ENTITY_INDEX_CACHE_KEY,
    load_entity_access_context,
    remember_entities,
)
from app.agents.actions.knowledge_graph.ops.entity_records import (
    LOOKUP_FAILED_MSG,
    record_line,
)
from app.agents.actions.knowledge_graph.ops.entity_search import (
    COUNT_NOTE,
    COVERAGE_NOTE,
    DEADLINE_SECONDS,
)
from app.agents.actions.knowledge_graph.views import _short
from app.agents.agent_loop.entity_search_tool import entity_search_offered_in
from app.core.org_context import spawn_in_request
from app.modules.agents.privacy.ledger import note_shown
from app.modules.agents.qna.chat_state import remember_record_ids
from app.modules.named_entities.coref import names_one_organization
from app.modules.named_entities.domain.kinds import (
    VALUE_KINDS,
    EntityKind,
    kind_family,
    spec_for,
)
from app.modules.retrieval.entity_permissions import (
    NAMED_ENTITY_TYPE,
    ORGANIZATION_ENTITY_TYPE,
    SEARCH_SCOPE_MAX_ENTITIES,
    SEARCH_SCOPE_MAX_RECORDS,
    SEARCH_SCOPE_MAX_SCAN,
    SEARCHABLE_ENTITY_TYPES,
    EntityAccessError,
    first_readable_offsets,
    list_accessible_entity_records,
    readable_linked_named_entities,
    spellings_on,
)
from app.modules.retrieval.provenance import graph_record_refs, note_retrieved_by
from app.utils.chat_helpers import (
    get_record_id_shortener_if_enabled,
    resolve_frontend_url,
)

if TYPE_CHECKING:
    from app.modules.agents.qna.chat_state import ChatState
    from app.modules.retrieval.entity_permissions import (
        EntityAccessContext,
        EntityRecordPage,
    )
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

_DEFAULT_LIMIT = 20
_MAX_LIMIT = 50
_EXAMPLES = 3
# The example records are printed in full and remembered for citation: a bound keeps a
# 50-entity reply readable.
_MAX_EXAMPLE_RECORDS = 30
NO_RECORDS_MSG = "No readable records mention that entity."
NAMED_ENTITIES_DISABLED_MSG = "Named-entity lookup is not enabled."
TOO_SLOW_MSG = "Listing the records took too long; try again, or pass fewer entity ids."
_NAME_SECONDS = 2.0
_ORGANIZATION_KINDS = frozenset(k.value for k in kind_family(EntityKind.ORGANIZATION))
# Tried in this order for an id no search in the request typed: ids are unique only within
# a collection, so one id is listed as one type, never as the union of several.
_OTHER_TYPES = (
    "organization", "record_group", "person", "record",
    *sorted(
        SEARCHABLE_ENTITY_TYPES - {"organization", "record_group", "person", "record", NAMED_ENTITY_TYPE},
    ),
)


@dataclass
class _Readable:
    """The readable records that mention the entity (or link it), one per document, and
    the type each id was listed as."""

    records: list[dict[str, Any]] = field(default_factory=list)
    complete: bool = True
    types: dict[str, str] = field(default_factory=dict)
    # Each id's first readable record: the one that is sure to link it.
    first_record: dict[str, str] = field(default_factory=dict)


def _default_kinds() -> frozenset[EntityKind]:
    """Named things, not contact details: an email or phone pattern is listed only when asked for."""
    return frozenset(kind for kind in EntityKind if (spec := spec_for(kind)) is not None and spec.resolvable)


def _wanted_kinds(requested: list[str] | None) -> tuple[frozenset[str], list[str]]:
    """The kinds to list, each with the kinds the extractor may file it under ("location"
    takes in cities), and a note per requested kind that is not an entity kind."""
    if isinstance(requested, str):
        requested = [requested]  # one kind sent bare, not split into letters
    if not requested:
        return frozenset(kind.value for kind in _default_kinds()), []
    kinds: set[str] = set()
    notes: list[str] = []
    for value in (str(k).strip().casefold() for k in requested if str(k).strip()):
        try:
            kind = EntityKind(value)
        except ValueError:
            notes.append(f"'{value}' is not a named-entity kind and was ignored.")
            continue
        if kind in VALUE_KINDS:
            notes.append(f"'{value}' values are found with knowledgegraph__find_records_by_value.")
            continue
        kinds.update(member.value for member in kind_family(kind))
    return frozenset(kinds), notes


async def execute_find_co_mentioned_entities(
    state: ChatState,
    *,
    entity_ids: list[str] | None,
    kinds: list[str] | None = None,
    limit: int = _DEFAULT_LIMIT,
) -> tuple[bool, str]:
    if not state or not state.get("graph_provider"):
        return False, "Knowledge graph tool state not initialized."
    if not await _named_entities_enabled(state):
        return False, NAMED_ENTITIES_DISABLED_MSG
    shortener = get_record_id_shortener_if_enabled(state)
    wanted = [str(i).strip() for i in entity_ids or [] if str(i).strip()]
    ids = list(dict.fromkeys(shortener.resolve(i) if shortener is not None else i for i in wanted))
    if not ids:
        return False, "Pass entity_ids: the ids search_entities returned for one entity."
    wanted_kinds, kind_notes = _wanted_kinds(kinds)
    if not wanted_kinds:
        valid = ", ".join(sorted(kind.value for kind in EntityKind if kind not in VALUE_KINDS))
        return False, " ".join([*kind_notes, f"Pass kinds from: {valid}."])
    graph: IGraphDBProvider = state["graph_provider"]
    remembered: dict[str, dict[str, str]] = state.get(ENTITY_INDEX_CACHE_KEY) or {}
    deadline = time.monotonic() + DEADLINE_SECONDS
    readable = _Readable()
    try:
        context = await load_entity_access_context(state)
        org_id = context.org_id
        # An id from an earlier answer may have been merged since: list the node it moved to.
        redirects = await graph.resolve_named_entity_redirects(org_id, ids) or {}
        ids = list(dict.fromkeys(redirects.get(i) or i for i in ids))
        try:
            types = {i: t for i in ids if (t := (remembered.get(i) or {}).get("type")) in SEARCHABLE_ENTITY_TYPES}
            await asyncio.wait_for(_fill_readable(graph, context, ids, types, readable), deadline - time.monotonic())
        except TimeoutError:
            # Keep what was listed: a sample, said so, rather than nothing.
            readable.complete = False
        if not readable.records:
            # The same reply for an unknown id, one the user cannot reach, one with no
            # readable records and one whose scan ran out first: none may be told apart.
            return True, NO_RECORDS_MSG
        rows = await asyncio.wait_for(
            graph.get_named_entity_mentions_from_records(org_id, [r["_key"] for r in readable.records]),
            max(deadline - time.monotonic(), 1.0),
        )
    except TimeoutError:
        return False, TOO_SLOW_MSG
    except EntityAccessError:
        logger.warning("find_co_mentioned_entities failed", exc_info=True)
        return False, LOOKUP_FAILED_MSG
    names = {i: n for i in ids if (n := (remembered.get(i) or {}).get("name"))}
    names.update(await _organization_names(graph, context, [i for i in ids if i not in names], readable))
    linked_self_ids = await _linked_subject_ids(graph, context, ids, readable, deadline=deadline)
    return True, await _render(
        state, context, ids, readable, rows or [], wanted_kinds, kind_notes, limit, shortener,
        [names[i] for i in ids if i in names],
        linked_self_ids=linked_self_ids,
    )


async def _linked_subject_ids(
    graph: IGraphDBProvider,
    context: EntityAccessContext,
    ids: list[str],
    readable: _Readable,
    *,
    deadline: float,
) -> set[str]:
    """Permitted ``sameAs`` named-entity ids of any organisation subject, bounded by the request deadline."""
    org_ids = [
        i for i in ids
        if readable.types.get(i) == ORGANIZATION_ENTITY_TYPE and i in readable.first_record
    ]
    if not org_ids or not inspect.iscoroutinefunction(getattr(graph, "get_named_entities_for_organizations", None)):
        return set()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return set()
    try:
        linked = await asyncio.wait_for(
            readable_linked_named_entities(graph, context, org_ids, verify_sources=False),
            remaining,
        )
    except TimeoutError:
        logger.warning("co_mentions linked named-entity lookup timed out", exc_info=True)
        return set()
    except EntityAccessError:
        logger.warning("co_mentions linked named-entity lookup failed", exc_info=True)
        return set()
    return {row["entityId"] for items in linked.values() for row in items if row.get("entityId")}


async def _organization_names(
    graph: IGraphDBProvider, context: EntityAccessContext, ids: list[str], readable: _Readable,
) -> dict[str, str]:
    """Each organisation subject's name as a readable record links it, for a call that was
    not shown it (the HTTP route answers afresh). Without it the organisation's own
    named entity would read as one of its co-mentions. An id whose name cannot be read
    is left out."""
    accounts = [i for i in ids if readable.types.get(i) == "organization" and i in readable.first_record]
    records = list(dict.fromkeys(readable.first_record[i] for i in accounts))
    if not records:
        return {}
    tasks: list[asyncio.Task] = []
    try:
        tasks.extend(spawn_in_request(graph.get_record_organizations(r, context.org_id)) for r in records)
        async with asyncio.timeout(_NAME_SECONDS):
            linked = await asyncio.gather(*tasks)
    except Exception:
        # Only the heading and the self-rows depend on them: the listing stands without them.
        logger.warning("find_co_mentioned_entities: organisation name lookup failed", exc_info=True)
        return {}
    finally:
        # gather does not cancel the other lookups when one fails: left running, they would
        # outlive the budget.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    by_record = dict(zip(records, linked))
    names: dict[str, str] = {}
    for account in accounts:
        orgs = by_record[readable.first_record[account]] or []
        if name := next((str(o["name"]) for o in orgs if o.get("id") == account and o.get("name")), None):
            names[account] = name
    return names


async def _render(
    state: ChatState,
    context: EntityAccessContext,
    ids: list[str],
    readable: _Readable,
    rows: list[dict[str, Any]],
    wanted_kinds: frozenset[str],
    kind_notes: list[str],
    limit: int,
    shortener: object,
    subject_names: list[str] | None = None,
    linked_self_ids: set[str] | None = None,
) -> str:
    by_key = {r["_key"]: r for r in readable.records}
    # Only the readable records' own mentions count, whatever the read returned.
    rows = [row for row in rows if row.get("recordId") in by_key]
    own = set(ids)
    excluded = own | (linked_self_ids or set())
    named = spellings_on(row for row in rows if row.get("entityId") in own)
    others = [row for row in rows if row.get("entityId") not in excluded and str(row.get("kind")) in wanted_kinds]
    spelled = spellings_on(others)
    linked_subject = any(readable.types.get(i, NAMED_ENTITY_TYPE) != NAMED_ENTITY_TYPE for i in ids)
    if linked_subject and subject_names:
        # The records of an organisation (or group, topic ...) also name it: that named
        # entity is the subject itself, not one mentioned with it. Each id is one subject.
        kinds = {str(row["entityId"]): str(row.get("kind") or "") for row in others}
        spelled = {
            e: n for e, n in spelled.items()
            if not any(_same_name(subject, n, kinds.get(e, "")) for subject in subject_names)
        }
    mentioned_in: dict[str, list[str]] = {}
    kind_of: dict[str, str] = {}
    for row in others:
        entity_id = str(row["entityId"])
        if entity_id not in spelled:
            continue  # no readable record spells it: never show the stored name
        records = mentioned_in.setdefault(entity_id, [])
        if row["recordId"] not in records:
            records.append(row["recordId"])
        kind_of[entity_id] = str(row.get("kind") or "")
    try:
        asked = int(limit or _DEFAULT_LIMIT)
    except (TypeError, ValueError):
        asked = _DEFAULT_LIMIT
    bounded = min(max(1, asked), _MAX_LIMIT)
    ranked = sorted(mentioned_in, key=lambda e: (-len(mentioned_in[e]), spelled[e].casefold(), e))[:bounded]
    # A named entity is spelled as its readable records spell it; another type has no
    # mention rows, so it takes the name search_entities showed the user.
    subject_name = next((named[i] for i in ids if i in named), None) or next(iter(subject_names or []), None)
    subject = f'"{subject_name}"' if subject_name else "that entity"
    # The cap is shared across ids, so with several the sample is not the newest overall.
    newest = " (the newest)" if len(ids) == 1 else ""
    scope = (
        f"all {len(readable.records)} readable records"
        if readable.complete else f"a sample of {len(readable.records)} readable records{newest}"
    )
    verb = "mention or are linked to" if linked_subject else "mention"
    notes = " ".join(kind_notes)
    if not ranked:
        return " ".join(filter(None, [f"No other entities of these kinds are mentioned in {scope} that {verb} {subject}.", notes]))

    frontend_url = await resolve_frontend_url(state.get("config_service"))
    lines = [f"Entities mentioned with {subject}, counted over {scope} that {verb} it:"]
    if notes:
        lines.append(notes)
    examples: list[str] = []
    for entity_id in ranked:
        pool = mentioned_in[entity_id]
        # Prefer records already shown, so the examples stay few.
        sample = sorted(pool, key=lambda r: r not in examples)[:_EXAMPLES]
        sample = [r for r in sample if r in examples or len(examples) < _MAX_EXAMPLE_RECORDS]
        examples.extend(r for r in sample if r not in examples)
        refs = ", ".join(_short(r, shortener) for r in sample)  # type: ignore[arg-type]
        lines.append(
            f"- {spelled[entity_id]} ({kind_of[entity_id]}) | entity_id={entity_id} | "
            f"{len(pool)} record{'s' if len(pool) != 1 else ''}" + (f", e.g. {refs}" if refs else "")
        )
    lines.append("")
    lines.append("Example records:")
    lines.extend(record_line(by_key[r], context, shortener, frontend_url) for r in examples)  # type: ignore[arg-type]
    lines.append("")
    lines.append(f"Note: {COUNT_NOTE} {COVERAGE_NOTE}")
    hint = "Next: knowledgegraph__find_records_by_entity(entity_id=...) lists every record of one of them"
    if entity_search_offered_in(state):
        hint += '; knowledgegraph__search_by_entities(mentions=[...], match="all") lists the records naming both'
    lines.append(hint + ".")
    # The names and counts come from every readable record that mentions the entity.
    note_shown(records=[str(r.get("_key") or r.get("id")) for r in readable.records if r.get("_key") or r.get("id")])
    # So a follow-up find_records_by_entity or search(entity_ids=...) knows these ids.
    remember_entities(state, [{"entityId": e, "entityType": NAMED_ENTITY_TYPE, "name": spelled[e]} for e in ranked])
    remember_record_ids(state, examples, names={r: by_key[r].get("recordName") or "" for r in examples})
    note_retrieved_by(state, "entity", graph_record_refs([by_key[r] for r in examples]))
    return "\n".join(lines)


def _same_name(subject: str, name: str, kind: str) -> bool:
    if kind in _ORGANIZATION_KINDS:
        return names_one_organization(subject, name)
    return subject.casefold().split() == name.casefold().split()


async def _fill_readable(
    graph: IGraphDBProvider,
    context: EntityAccessContext,
    entity_ids: list[str],
    types: dict[str, str],
    readable: _Readable,
) -> None:
    """Readable records connected to any of ``entity_ids``, one per document (copies of a
    file count once), up to the search-scope cap shared across the ids. Fills
    ``readable`` as it goes, so a deadline keeps what was listed.

    An id is listed as its type in ``types``. An id without one (the HTTP route answers
    each call afresh, and an id may come from an earlier turn) is listed as a named
    entity; when that finds no record at all, one access-checked probe over the other
    types, shared by every such id, says which type has a readable record."""
    seen: set[str] = set()
    if len(entity_ids) > SEARCH_SCOPE_MAX_ENTITIES:
        readable.complete = False
    untyped: list[str] = []
    for entity_id in entity_ids[:SEARCH_SCOPE_MAX_ENTITIES]:
        page = await _add_page(graph, context, entity_id, types.get(entity_id) or NAMED_ENTITY_TYPE, None, readable, seen)
        if page is None:
            return
        if entity_id not in types and not page.records and page.next_cursor is None and not page.capped:
            untyped.append(entity_id)
    if not untyped:
        return
    # An id the probe's deadline leaves undecided reads as one with no readable record:
    # telling the two apart would say it has records the user cannot read.
    found = await first_readable_offsets(
        graph, context, [{"id": entity_id, "type": entity_type} for entity_id in untyped for entity_type in _OTHER_TYPES],
    )
    for entity_id in untyped:
        typed = next(((t, found[(t, entity_id)]) for t in _OTHER_TYPES if (t, entity_id) in found), None)
        if typed is None:
            # It may be an id the deadline stopped before its readable record was found, so
            # the records listed may not be all of them. Said for every such id alike.
            readable.complete = False
        elif await _add_page(graph, context, entity_id, typed[0], str(typed[1]), readable, seen) is None:
            return


async def _add_page(
    graph: IGraphDBProvider,
    context: EntityAccessContext,
    entity_id: str,
    entity_type: str,
    cursor: str | None,
    readable: _Readable,
    seen: set[str],
) -> EntityRecordPage | None:
    """Add one listing of the entity's readable records; None when the cap was already reached."""
    remaining = SEARCH_SCOPE_MAX_RECORDS - len(readable.records)
    if remaining <= 0:
        readable.complete = False
        return None
    readable.types[entity_id] = entity_type
    page = await list_accessible_entity_records(
        graph, context, entity_id=entity_id, entity_type=entity_type, cursor=cursor,
        limit=remaining, max_scan=SEARCH_SCOPE_MAX_SCAN,
    )
    if page.next_cursor is not None or page.capped:
        readable.complete = False
    if page.records and page.records[0].get("_key"):
        readable.first_record.setdefault(entity_id, str(page.records[0]["_key"]))
    for record in page.records:
        document = record.get("virtualRecordId") or record.get("_key")
        if record.get("_key") and document not in seen:
            seen.add(document)
            readable.records.append(record)
    return page


__all__ = ["execute_find_co_mentioned_entities"]
