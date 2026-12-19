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

The engine lists only indexed records, so a record not indexed yet (one a read parses on demand, ``parse_now``) is
never in the scope. The gate admits such a record when its own person edges match the turn's people, read by the
engine's own per-record predicate (``record_filter.engine.admitted_by_kinds``) in the graph store, org-scoped and
bounded by the ids asked about; the caller's access check still decides whether the reader may open it.

The scope is kept for the turn. A content record it misses that was indexed after the scope was read makes the gate
read the scope again (once per record and index time), so a record indexed mid-turn is not refused for the rest of it.

An id the gate is asked about counts only when it names a live record, record group or app of the turn's org (read
in the graph store, org-scoped): another org's id, a trashed one or a guessed one is refused, as the tools' own checks
refuse it.

A turn without people asks nothing here. A filter that names no readable record is a scope that admits nothing. Any
other early answer (too broad, timed out, the access check unavailable) fails closed: the tool reports that it could
not check, never an unfiltered answer.
"""
from __future__ import annotations

import itertools
import json
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.ops.scope import search_scope
from app.core import org_context
from app.exceptions.fastapi_responses import Status
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.harness.knowledge.caller import caller_user_id_of
from app.modules.retrieval.selection_scope import SelectionScope
from app.modules.retrieval.turn_filters import token_user_id_of
from app.services.graph_db.common.record_visibility import (
    HAS_INDEXED_COPY,
    is_live_record,
    is_searchable_record,
)
from app.services.graph_db.interface.graph_db_provider import (
    PEOPLE_FILTER_KEY,
    STRICT_SCOPE_FILTER_KEY,
)
from app.utils.record_access import knowledge_user_id_of
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

TURN_PEOPLE_SCOPE_KEY = "_kg_turn_people_scope"

# What the gate reads of each record it is asked about: its kind (folder, chat content), whether it is live and not a
# placeholder, how far its indexing stands, and when it was last indexed. Its org is checked by the store's predicate.
_RECORD_FIELDS = [
    "id", "isFile", "mimeType", "isDeleted", "isPlaceholder", "isInternal", "connectorName", "recordType",
    "indexingStatus", HAS_INDEXED_COPY, "lastIndexTimestamp",
]

# How far before the scope was read a miss's index time still makes the gate read it again: the indexing service
# stamps the time on its own clock.
_INDEXED_AFTER_SLACK_MS = 30_000
# Orders the scope reads of a process as they begin; the millisecond clock cannot tell apart two begun in one millisecond.
_READ_ORDER = itertools.count()

_NOTHING_MATCHED = frozenset({Status.EMPTY_RESPONSE.value, Status.ACCESSIBLE_RECORDS_NOT_FOUND.value})


def turn_people_clauses(state: Mapping[str, Any] | None) -> list[dict] | None:
    """The turn's ``filters.people`` clauses, or None when the turn names no one (absent or empty)."""
    clauses = ((state or {}).get("filters") or {}).get(PEOPLE_FILTER_KEY)
    return list(clauses) if clauses else None


async def turn_people_scope(state: dict[str, Any] | None, *, fresh: bool = False) -> SelectionScope | None:
    """The records the turn's people admit, as a scope of record ids; None for a turn without people. Read once per
    turn and kept; ``fresh`` reads it again and keeps the new one.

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
    if not fresh and isinstance(cached, _KeptScope) and cached.key == key:
        return cached.people

    retrieval = state.get("retrieval_service")
    # Taken before the read: a record indexed while it runs counts as indexed after it.
    read_at = get_epoch_timestamp_in_ms()
    order = next(_READ_ORDER)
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
    # Another call of the turn may have stored a scope read after this one began: that newer scope stays, with the
    # index times it marked re-checked.
    stored = state.get(TURN_PEOPLE_SCOPE_KEY)
    if isinstance(stored, _KeptScope) and stored.key == key and stored.order > order:
        return stored.people
    rechecked = stored.rechecked if isinstance(stored, _KeptScope) and stored.key == key else {}
    state[TURN_PEOPLE_SCOPE_KEY] = _KeptScope(key, people, read_at, rechecked, order)
    return people


class _KeptScope:
    """The turn's people scope as kept in its state: the inputs it was read for, when it was read, the misses
    already read again (record id -> the index time that made the gate read it), and where its read began in
    ``_READ_ORDER``."""

    __slots__ = ("key", "order", "people", "read_at", "rechecked")

    def __init__(
        self, key: str, people: SelectionScope, read_at: int, rechecked: dict[str, int], order: int,
    ) -> None:
        self.key, self.people, self.read_at, self.rechecked, self.order = key, people, read_at, rechecked, order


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

    A content record the kept scope misses that was indexed after the scope was read makes it read the scope again
    (once per record and index time); the scope is kept for every other id.

    Raises:
        PermissionVerificationUnavailableError: the scope or the node kinds could not be read.
    """
    people = await turn_people_scope(state)
    if people is None:
        return None
    kept, misses = await _held(people, state, graph_provider, org_id, node_ids)
    stored = (state or {}).get(TURN_PEOPLE_SCOPE_KEY)
    if isinstance(stored, _KeptScope) and stored.people is not people:
        # Another call of the turn read the scope again meanwhile: the newer scope answers for the misses, and a miss
        # indexed after that read is read again below as for any kept scope.
        current = await turn_people_scope(state)
        stored = (state or {}).get(TURN_PEOPLE_SCOPE_KEY)
        if current is None or not isinstance(stored, _KeptScope) or stored.people is not current:
            return kept
        kept |= {i for i in misses if i in current.records}
        misses = {i: at for i, at in misses.items() if i not in kept}
    if not isinstance(stored, _KeptScope):
        return kept
    since = stored.read_at - _INDEXED_AFTER_SLACK_MS
    late = {i: at for i, at in misses.items() if at > since and stored.rechecked.get(i) != at}
    if not late:
        return kept
    renewed = await turn_people_scope(state, fresh=True)
    # Marked only once the read succeeded: after a failed one the next call tries again.
    stored.rechecked.update(late)
    return kept | {i for i in late if renewed is not None and i in renewed.records}


async def ids_by_people_scope(
    people: SelectionScope | None,
    state: dict[str, Any] | None,
    graph_provider: IGraphDBProvider,
    org_id: str,
    node_ids: Iterable[str],
) -> set[str] | None:
    """``ids_by_turn_people`` for a people scope already in hand (a search's own). ``state`` only names the
    conversation's attachments and may be None. None for no scope (all of ``node_ids``).

    A content record the scope does not name is kept when it is not indexed yet (a read parses it on demand) and its
    own person edges match the turn's people (``_unindexed_by_people``); that needs the turn's clauses, so a scope in
    hand without ``state`` keeps only what it names.

    Raises:
        PermissionVerificationUnavailableError: the node kinds or the person edges could not be read.
    """
    if people is None:
        return None
    return (await _held(people, state, graph_provider, org_id, node_ids))[0]


async def _held(
    people: SelectionScope,
    state: dict[str, Any] | None,
    graph_provider: IGraphDBProvider,
    org_id: str,
    node_ids: Iterable[str],
) -> tuple[set[str], dict[str, int]]:
    """``ids_by_people_scope``'s answer, and the content records it refused that are indexed now, with the time each
    was last indexed (``ids_by_turn_people`` reads the scope again for one indexed after it was read)."""
    # No stored id holds a NUL byte (PostgreSQL text refuses one), so such an id names nothing: refused unread.
    ids = [i for i in dict.fromkeys(node_ids) if i and "\x00" not in i]
    kept = {i for i in ids if i in people.records}
    rest = [i for i in ids if i not in kept]
    if not rest:
        return kept, {}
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
                return_fields=list(_RECORD_FIELDS), raise_on_error=True,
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
    # Any other record is outside the people, unless it is not indexed yet and its own edges match them.
    containers = (CollectionNames.RECORD_GROUPS.value, CollectionNames.APPS.value)
    kept |= {i for i in rest if kinds.get(i) in containers or (i in records and is_folder_record(records[i]))}
    content = [i for i in rest if i not in kept and i in records]
    unindexed = [i for i in content if _awaits_parse(records[i])]
    if unindexed and state is not None:
        kept |= await _unindexed_by_people(state, graph_provider, org_id, unindexed)
    misses = {
        i: at for i in content
        if i not in kept and (at := _indexed_at(records[i])) is not None
    }
    return kept, misses


def _awaits_parse(row: Mapping[str, Any]) -> bool:
    """A live content record, neither a placeholder, internal nor chat content, that no index holds yet and that a
    read may parse on demand (``parse_now.ELIGIBLE_STATUSES``). Anything unknown is not. Whose org it is, the store's
    predicate decides (``_unindexed_by_people``)."""
    from app.modules.authz.chat_content_access import is_chat_content
    from app.modules.pipeline.parse_now import ELIGIBLE_STATUSES

    return (
        is_live_record(row)
        and row.get("isPlaceholder") is not True and row.get("isInternal") is not True and not is_chat_content(row)
        and not is_searchable_record(row) and row.get("indexingStatus") in ELIGIBLE_STATUSES
    )


def _indexed_at(row: Mapping[str, Any]) -> int | None:
    """When a live, indexed record was last indexed; None for any other record or an unreadable time. It only makes
    the gate read the turn's scope again, which reads the turn's org alone."""
    at = row.get("lastIndexTimestamp")
    if not is_live_record(row) or not is_searchable_record(row):
        return None
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        return None
    return int(at)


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


async def _unindexed_by_people(
    state: dict[str, Any],
    graph_provider: IGraphDBProvider,
    org_id: str,
    record_ids: list[str],
) -> set[str]:
    """Of ``record_ids`` (records not indexed yet), those whose own person edges match every one of the turn's people
    clauses: the clauses resolved as the search resolves them (``resolve_people_refs``: the org's people, the roles'
    edge types, ``self`` as the token's user) and the engine's per-record predicate (``admitted_by_kinds``), read in
    the graph store for this org only. No access check: the caller's decides.

    Raises:
        PermissionVerificationUnavailableError: the clauses or the edges could not be read, or another org is bound.
    """
    clauses = turn_people_clauses(state)
    if not clauses:
        return set()
    from app.agents.actions.knowledge_graph.ops.people_args import (
        _org_bound,
        _self_user_id,
    )
    from app.modules.retrieval.people_filter import resolve_people_refs
    from app.modules.retrieval.record_filter import budget
    from app.modules.retrieval.record_filter.engine import admitted_by_kinds
    from app.modules.retrieval.record_filter.kinds import PeopleKind
    from app.services.graph_db.common.record_filter_spec import PeopleSpec

    bound = org_context.bound_org_id()
    if not org_id or (bound is not None and bound != org_id):
        raise PermissionVerificationUnavailableError()
    size = budget.page_size()
    admitted: set[str] = set()
    try:
        with _org_bound(org_id):
            refs = await resolve_people_refs(
                graph_provider, org_id=org_id, user_id=_self_user_id(state), clauses=clauses,
            )
            if refs is None:
                return set()
            kinds = [PeopleKind(PeopleSpec.from_ref(ref)) for ref in refs]
            for start in range(0, len(record_ids), size):
                admitted |= await admitted_by_kinds(graph_provider, org_id, kinds, record_ids[start:start + size])
    except PermissionVerificationUnavailableError:
        raise
    except Exception as exc:  # a malformed clause or a failed read: never answered as "no match" or "all"
        raise PermissionVerificationUnavailableError() from exc
    return admitted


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
