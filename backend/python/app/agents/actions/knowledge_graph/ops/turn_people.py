"""The turn's ``filters.people`` for the knowledge tools that reach records by id, name, entity or folder.

The content searches send the turn's people to the retrieval service with every search (``turn_filters``). The tools
that reach records another way (``fetch_record``, ``navigate``, ``list_files``, ``lookup_record`` and the entity tools)
hold to the same people through one scope: the records the retrieval service's record-filter engine admits for the
turn's people, roles and sources, read once per turn (``turn_people_scope``). It is a ``SelectionScope`` of records,
so the entity tools take it as one more row scope and the others keep a record only when the scope names it. A tool's
own ``people`` argument narrows inside it and never widens past it.

``ids_by_turn_people`` is the gate every tool that returns records by id, name or folder goes through (through
``scope.ids_within_scope``, ``ids_outside_scope`` and ``navigation_nameable_ids``, or directly in a listing), so a new
tool that uses the scope checks inherits it. The entity tools take the scope as a row scope instead.

An id the gate is asked about counts only when it names a live record, record group or app of the turn's org (read
in the graph store, org-scoped): another org's id, a trashed one or a guessed one is refused, as the tools' own checks
refuse it. An id with a NUL byte names nothing and is refused unread.

A turn without people asks nothing here. A filter that names no readable record is a scope that admits nothing. Any
other early answer (too broad, timed out, the access check unavailable) fails closed: the tool reports that it could
not check, never an unfiltered answer.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.ops.scope import search_scope
from app.core import org_context
from app.exceptions.fastapi_responses import Status
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.harness.knowledge.caller import caller_user_id_of
from app.modules.retrieval.selection_scope import SelectionScope
from app.modules.retrieval.turn_filters import token_user_id_of
from app.services.graph_db.interface.graph_db_provider import (
    PEOPLE_FILTER_KEY,
    STRICT_SCOPE_FILTER_KEY,
)
from app.utils.record_access import knowledge_user_id_of

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

TURN_PEOPLE_SCOPE_KEY = "_kg_turn_people_scope"
# The turn's people as the stores' person refs, read once per turn for the records the scope misses.
TURN_PEOPLE_REFS_KEY = "_kg_turn_people_refs"

_NOTHING_MATCHED = frozenset({Status.EMPTY_RESPONSE.value, Status.ACCESSIBLE_RECORDS_NOT_FOUND.value})


def turn_people_clauses(state: Mapping[str, Any] | None) -> list[dict] | None:
    """The turn's ``filters.people`` clauses, or None when the turn names no one (absent or empty)."""
    clauses = ((state or {}).get("filters") or {}).get(PEOPLE_FILTER_KEY)
    return list(clauses) if clauses else None


async def turn_people_scope(state: dict[str, Any] | None) -> SelectionScope | None:
    """The records the turn's people admit, as a scope of record ids; None for a turn without people.

    Raises:
        PermissionVerificationUnavailableError: the scope could not be read (no retrieval service, an outage, a
            filter too broad or timed out). Never answered as "no filter".
    """
    clauses = turn_people_clauses(state)
    if clauses is None or state is None:
        return None
    groups: dict[str, Any] = {**search_scope(state).to_filter_groups(), PEOPLE_FILTER_KEY: clauses}
    if (state.get("filters") or {}).get(STRICT_SCOPE_FILTER_KEY):
        groups[STRICT_SCOPE_FILTER_KEY] = True
    # As every knowledge tool reads it (``people_args._org_of``); imported here, as people_args imports this module's users.
    from app.agents.actions.knowledge_graph.ops.people_args import _org_bound, _org_of

    org_id = _org_of(state)
    if not org_id:
        raise PermissionVerificationUnavailableError()
    reader = knowledge_user_id_of(state)
    caller = caller_user_id_of(state.get("user_info"))
    self_user = token_user_id_of(state)
    key = json.dumps([org_id, groups, reader, caller, self_user], sort_keys=True, default=str)
    cached = state.get(TURN_PEOPLE_SCOPE_KEY)
    if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == key:
        return cached[1]

    retrieval = state.get("retrieval_service")
    if retrieval is None:
        raise PermissionVerificationUnavailableError()
    # The tool may run with no org bound; on PostgreSQL every read the scope makes is scoped to the bound org.
    with _org_bound(org_id):
        scope = await retrieval.allowed_scope(
            reader, org_id, groups, caller_user_id=caller, people_self_user_id=self_user,
        )
    if scope.early is not None:
        if scope.early.get("status") not in _NOTHING_MATCHED:
            raise PermissionVerificationUnavailableError()
        people = SelectionScope()
    elif scope.checked is None:
        raise PermissionVerificationUnavailableError()
    else:
        people = people_scope_of_checked(scope.checked)
    state[TURN_PEOPLE_SCOPE_KEY] = (key, people)
    return people


def people_scope_of_checked(checked: Mapping[str, str]) -> SelectionScope:
    """The people scope of a search's ``Scope.checked`` (virtual record id -> the record that decides it)."""
    return SelectionScope(records={str(record): (str(vrid), "") for vrid, record in checked.items()})


async def ids_by_turn_people(
    state: dict[str, Any] | None,
    graph_provider: IGraphDBProvider,
    org_id: str,
    node_ids: Iterable[str],
) -> set[str] | None:
    """Of ``node_ids``, those the turn's people let a tool return; None for a turn without people (all of them).

    The one gate every tool that returns records by id, name or folder goes through (``scope.ids_within_scope``
    and the listings call it): a content record only when the people scope admits it; a file attached to this
    conversation always (it is part of the question, as for the turn's sources); a folder, a record group or an
    app always, since none of them has an author and they lead to the records that do. It only narrows: the
    caller still applies its own access check.

    The scope is read once per turn and holds only records indexed by then (it is keyed by virtual record id). A
    record it misses is asked about directly (``get_record_ids_matching``), so a record by the turn's people that
    was indexed later, or is not indexed yet, is still admitted.

    Raises:
        PermissionVerificationUnavailableError: the scope or the node kinds could not be read.
    """
    # No stored id holds a NUL byte (PostgreSQL text refuses one), so such an id names nothing: refused unread.
    ids = [i for i in dict.fromkeys(node_ids) if i and "\x00" not in i]
    people = await turn_people_scope(state)
    if people is None:
        return None
    held, missed = await _held_by_scope(people, state, graph_provider, org_id, ids)
    if missed:
        held |= await _matching_turn_people(state, graph_provider, org_id, missed)
    return held


async def _matching_turn_people(
    state: dict[str, Any] | None, graph_provider: IGraphDBProvider, org_id: str, record_ids: list[str],
) -> set[str]:
    """Of ``record_ids``, the records that pass the turn's people, read from each record's own edges, and that the
    person a run acts for can open (the scope's records are checked for them too). No other access check and no
    indexing gate: the caller applies its own reader check, as for the scope's records.

    Raises:
        PermissionVerificationUnavailableError: the people or the records could not be read.
    """
    from app.agents.actions.knowledge_graph.ops.people_args import (
        _org_bound,
        _self_user_id,
    )
    from app.modules.retrieval.people_filter import resolve_people_refs
    from app.services.graph_db.common.utils import RECORDS_MATCHING_MAX_IDS

    clauses = turn_people_clauses(state)
    if clauses is None or state is None:
        return set()
    user_id = _self_user_id(state)
    key = json.dumps([org_id, clauses, user_id], sort_keys=True, default=str)
    cached = state.get(TURN_PEOPLE_REFS_KEY)
    found: set[str] = set()
    try:
        with _org_bound(org_id):
            if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == key:
                refs = cached[1]
            else:
                refs = await resolve_people_refs(graph_provider, org_id=org_id, user_id=user_id, clauses=clauses)
                state[TURN_PEOPLE_REFS_KEY] = (key, refs)
            if refs is None:
                return set()
            for start in range(0, len(record_ids), RECORDS_MATCHING_MAX_IDS):
                found |= await graph_provider.get_record_ids_matching(
                    record_ids[start:start + RECORDS_MATCHING_MAX_IDS], org_id, people=refs,
                )
            found = await _caller_can_open(state, graph_provider, org_id, found)
    except PermissionVerificationUnavailableError:
        raise
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc
    return found


async def _caller_can_open(
    state: dict[str, Any], graph_provider: IGraphDBProvider, org_id: str, record_ids: set[str],
) -> set[str]:
    """``record_ids`` less those the person a service-account run acts for cannot open; all of them without one."""
    from app.agents.actions.knowledge_graph.ops.scope import (
        ids_the_user_can_read,
        turn_caller_key,
    )
    from app.harness.knowledge.caller import UNRESOLVED_CALLER

    if not record_ids:
        return record_ids
    caller_key = await turn_caller_key(state, graph_provider, org_id)
    if caller_key is None:
        return record_ids
    if caller_key == UNRESOLVED_CALLER:
        return set()
    return record_ids & await ids_the_user_can_read(graph_provider, caller_key, org_id, sorted(record_ids))


async def ids_by_people_scope(
    people: SelectionScope | None,
    state: dict[str, Any] | None,
    graph_provider: IGraphDBProvider,
    org_id: str,
    node_ids: Iterable[str],
) -> set[str] | None:
    """``ids_by_turn_people`` for a people scope already in hand (a search's own). ``state`` only names the
    conversation's attachments and may be None. None for no scope (all of ``node_ids``).

    Raises:
        PermissionVerificationUnavailableError: the node kinds could not be read.
    """
    if people is None:
        return None
    return (await _held_by_scope(people, state, graph_provider, org_id, node_ids))[0]


async def _held_by_scope(
    people: SelectionScope,
    state: dict[str, Any] | None,
    graph_provider: IGraphDBProvider,
    org_id: str,
    node_ids: Iterable[str],
) -> tuple[set[str], list[str]]:
    """``ids_by_people_scope``'s answer, and the content records of the turn's org it refused: the only ids the people
    lookup is asked about (an id the org has no live node for is never sent to it)."""
    # No stored id holds a NUL byte (PostgreSQL text refuses one), so such an id names nothing: refused unread.
    ids = [i for i in dict.fromkeys(node_ids) if i and "\x00" not in i]
    kept = {i for i in ids if i in people.records}
    rest = [i for i in ids if i not in kept]
    if not rest:
        return kept, []
    from app.agents.actions.knowledge_graph.ops.people_args import _org_bound
    from app.agents.actions.knowledge_graph.ops.scope import chat_attachment_ids
    from app.config.constants.arangodb import CollectionNames
    from app.modules.pipeline.parse_now import is_folder_record

    try:
        # A tool may run with no org bound; on PostgreSQL every read the gate makes is scoped to the turn's org.
        with _org_bound(org_id):
            kept |= await chat_attachment_ids(state or {}, graph_provider, org_id, rest)
            rest = [i for i in rest if i not in kept]
            kinds = await _org_node_kinds(graph_provider, org_id, rest) if rest else {}
            asked = [i for i in rest if kinds.get(i) == CollectionNames.RECORDS.value]
            rows = await graph_provider.get_nodes_by_field_in(
                CollectionNames.RECORDS.value, "id", asked,
                return_fields=["id", "isFile", "mimeType"], raise_on_error=True,
            ) if asked else []
    except PermissionVerificationUnavailableError:
        raise
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc
    wanted = set(asked)
    records = {
        key: row for row in rows or [] if isinstance(row, dict)
        if (key := str(row.get("id") or row.get("_key"))) in wanted
    }
    # This org's record groups and apps, and its folders: kept. An id this org has no live node for (another org's, a
    # trashed or a guessed one) names nothing the turn may show: refused, as the tools' own checks would refuse it.
    # Any other record is outside the people.
    containers = (CollectionNames.RECORD_GROUPS.value, CollectionNames.APPS.value)
    kept |= {i for i in rest if kinds.get(i) in containers or (i in records and is_folder_record(records[i]))}
    return kept, [i for i in rest if i not in kept and i in records]


async def _org_node_kinds(graph_provider: IGraphDBProvider, org_id: str, node_ids: list[str]) -> dict[str, str]:
    """``IGraphDBProvider.org_node_kinds`` for ``org_id`` (which must be the bound org, if one is), batched.

    Raises:
        PermissionVerificationUnavailableError: no org, another org bound, or the read failed or answered nonsense.
    """
    from app.agents.actions.knowledge_graph.ops.people_args import _org_bound
    from app.modules.retrieval.record_filter import budget

    bound = org_context.bound_org_id()
    if not org_id or (bound is not None and bound != org_id):
        raise PermissionVerificationUnavailableError()
    size = budget.page_size()
    found: dict[str, str] = {}
    with _org_bound(org_id):
        for start in range(0, len(node_ids), size):
            page = await graph_provider.org_node_kinds(org_id, node_ids[start:start + size])
            if not isinstance(page, dict):
                raise PermissionVerificationUnavailableError()
            found.update(page)
    return found


def admits_record(people: SelectionScope | None, record_id: str | None) -> bool:
    """Whether ``record_id`` may be returned under the turn's people: always without them."""
    return people is None or (bool(record_id) and record_id in people.records)


__all__ = [
    "TURN_PEOPLE_SCOPE_KEY",
    "admits_record",
    "ids_by_people_scope",
    "ids_by_turn_people",
    "people_scope_of_checked",
    "turn_people_clauses",
    "turn_people_scope",
]
