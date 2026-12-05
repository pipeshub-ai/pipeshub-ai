"""The turn's ``filters.people`` for the knowledge tools that reach records by id, name, entity or folder.

The content searches send the turn's people to the retrieval service with every search (``turn_filters``). The tools
that reach records another way (``fetch_record``, ``navigate``, ``list_files``, ``lookup_record`` and the entity tools)
hold to the same people through one scope: the records the retrieval service's record-filter engine admits for the
turn's people, roles and sources, read once per turn (``turn_people_scope``). It is a ``SelectionScope`` of records,
so the entity tools take it as one more row scope and the others keep a record only when the scope names it. A tool's
own ``people`` argument narrows inside it and never widens past it.

A turn without people asks nothing here. A filter that names no readable record is a scope that admits nothing. Any
other early answer (too broad, timed out, the access check unavailable) fails closed: the tool reports that it could
not check, never an unfiltered answer.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.ops.scope import search_scope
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
    from collections.abc import Mapping

TURN_PEOPLE_SCOPE_KEY = "_kg_turn_people_scope"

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
    reader = knowledge_user_id_of(state)
    caller = caller_user_id_of(state.get("user_info"))
    self_user = token_user_id_of(state)
    key = json.dumps([groups, reader, caller, self_user], sort_keys=True, default=str)
    cached = state.get(TURN_PEOPLE_SCOPE_KEY)
    if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == key:
        return cached[1]

    retrieval = state.get("retrieval_service")
    if retrieval is None:
        raise PermissionVerificationUnavailableError()
    scope = await retrieval.allowed_scope(
        reader, str(state.get("org_id") or ""), groups, caller_user_id=caller, people_self_user_id=self_user,
    )
    if scope.early is not None:
        if scope.early.get("status") not in _NOTHING_MATCHED:
            raise PermissionVerificationUnavailableError()
        people = SelectionScope()
    elif scope.checked is None:
        raise PermissionVerificationUnavailableError()
    else:
        people = SelectionScope(records={str(record): (str(vrid), "") for vrid, record in scope.checked.items()})
    state[TURN_PEOPLE_SCOPE_KEY] = (key, people)
    return people


def admits_record(people: SelectionScope | None, record_id: str | None) -> bool:
    """Whether ``record_id`` may be returned under the turn's people: always without them."""
    return people is None or (bool(record_id) and record_id in people.records)


__all__ = [
    "TURN_PEOPLE_SCOPE_KEY",
    "admits_record",
    "turn_people_clauses",
    "turn_people_scope",
]
