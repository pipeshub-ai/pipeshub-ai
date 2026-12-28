"""The ``people`` argument of ``search``, ``search_timeline``, ``summarize`` and ``navigate``.

Each entry names a person (a name, an email, or ``me``) and the roles they hold on a record. Who is shown is decided
from the reader's side only: the search's own reader-checked map (the reader, bounded by the caller in an on-behalf
run), then the name matched only among the nodes linked by those roles to a record of that map, in one read that starts
at those records: no cap runs before it, and no node linked only to unreadable records is shown, counted, used for a
label or able to change which names match. So the answer is the one the same world gives with every record the
reader cannot read deleted: a name that matches no one and a person whose linked records the reader cannot read get
the same reply, which never repeats what the model sent; several readable people of one name get the pick-by-email
reply, and nothing is searched. A failed or timed-out read is an error, never "no match".

A resolved entry is a ``filters.people`` clause (``ids``, or ``self`` for the token's own user); the retrieval service
holds every match to the records the reader can read.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.agent_loop_lib.tools.base import ParameterType, ToolParameter
from app.agents.actions.knowledge_graph.ops.entity_filters import (
    limited_scope_note,
    load_entity_access_context,
)
from app.agents.actions.knowledge_graph.ops.entity_records import LOOKUP_FAILED_MSG
from app.agents.actions.knowledge_graph.ops.people import (
    EMAILS_NOT_SHOWN,
    NO_EMAIL_TO_GIVE,
    SELF_NAMES,
    _members,
    _people,
    _person,
)
from app.agents.actions.knowledge_graph.ops.scope import search_scope
from app.agents.agent_loop.knowledge_graph_policy import knowledge_graph_policy_in
from app.core import org_context
from app.exceptions.fastapi_responses import Status
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.harness.knowledge.caller import caller_user_id_of
from app.modules.agents.privacy.ledger import note_unnamed
from app.modules.retrieval.filter_schema import PEOPLE_FILTER_KEY
from app.modules.retrieval.people_filter import (
    readable_people_named,
    resolve_people_refs,
)
from app.modules.retrieval.person_identity import Viewer, labels_for
from app.modules.retrieval.person_roles import (
    OFFERED_ROLE_NAMES,
    OFFERED_ROLES,
    edge_types_for,
)
from app.modules.retrieval.turn_filters import token_user_id_of
from app.services.graph_db.interface.graph_db_provider import STRICT_SCOPE_FILTER_KEY
from app.utils.error_class import log_failure
from app.utils.record_access import knowledge_user_id_of

if TYPE_CHECKING:
    from app.modules.agents.qna.chat_state import ChatState
    from app.modules.retrieval.entity_permissions import EntityAccessContext

logger = logging.getLogger(__name__)

MAX_PEOPLE_ARGS = 3
# Longer than any name or email address: such a value names no one, and is never sent to the graph.
_MAX_PERSON_CHARS = 320
_ENTRY_KEYS = frozenset({"person", "roles"})
_MAX_AMBIGUOUS_SHOWN = 20


class PeopleArgsError(ValueError):
    """The ``people`` argument is malformed. The message names the entry by position and never repeats a value."""


@dataclass(frozen=True)
class PeopleArgs:
    """``clauses`` are the ``filters.people`` clauses to search with (None: no ``people`` argument). ``reply``, when
    set, is the answer to give instead of searching: an ambiguous name or no readable match."""

    clauses: list[dict] | None
    reply: str | None = None


NO_PEOPLE = PeopleArgs(clauses=None)


def people_parameter(scope: str) -> ToolParameter:
    """The ``people`` parameter, its role enum and role descriptions taken from the registry."""
    roles = "; ".join(f"{r.name}: {r.description}" for r in OFFERED_ROLES)
    return ToolParameter(
        name="people",
        type=ParameterType.ARRAY,
        description=(
            f"Optional: only {scope} linked to these people, at most {MAX_PEOPLE_ARGS}. Each entry is "
            "{person, roles}: person is a full name, an email, or \"me\" for the user asking; roles are the ways "
            "the person is linked to a record, and any of them matches. A record must match every entry. "
            "If a name matches several people, the result lists them: call again with the email of the one meant. "
            f"Roles: {roles}. Example: \"files Priya wrote\" is "
            "[{\"person\": \"Priya\", \"roles\": [\"author\"]}]; \"tickets assigned to me\" is "
            "[{\"person\": \"me\", \"roles\": [\"assignee\"]}]. To list a person's records without a query, use "
            "knowledgegraph__find_records_by_person."
        ),
        required=False,
        items={
            "type": "object",
            "properties": {
                "person": {"type": "string", "description": "A full name, an email, or \"me\"."},
                "roles": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(OFFERED_ROLE_NAMES)},
                    "minItems": 1,
                    "description": "One or more roles; any of them matches.",
                },
            },
            "required": ["person", "roles"],
            "additionalProperties": False,
        },
        max_items=MAX_PEOPLE_ARGS,
    )


@dataclass(frozen=True)
class _Entry:
    position: int
    person: str
    roles: list[str]

    @property
    def is_self(self) -> bool:
        return self.person.casefold() in SELF_NAMES


def parse_people_args(people: object) -> list[_Entry]:
    """The entries of ``people``, checked before any lookup; ``PeopleArgsError`` otherwise."""
    if people is None:
        return []
    if not isinstance(people, list):
        raise PeopleArgsError("people must be a list of {person, roles} entries.")
    if len(people) > MAX_PEOPLE_ARGS:
        raise PeopleArgsError(f"people takes at most {MAX_PEOPLE_ARGS} entries.")
    entries: list[_Entry] = []
    for i, entry in enumerate(people):
        where = f"people[{i}]"
        if not isinstance(entry, dict):
            raise PeopleArgsError(f"{where} must be an object with person and roles.")
        if set(entry) - _ENTRY_KEYS:
            raise PeopleArgsError(f"{where} takes only person and roles.")
        person = entry.get("person")
        person = " ".join(person.split()) if isinstance(person, str) else ""
        if not person:
            raise PeopleArgsError(f"{where}.person is required: a full name, an email, or \"me\".")
        if len(person) > _MAX_PERSON_CHARS:
            raise PeopleArgsError(f"{where}.person is too long to name a person.")
        raw_roles = entry.get("roles")
        if isinstance(raw_roles, str):
            raw_roles = [raw_roles]
        if not isinstance(raw_roles, list) or not raw_roles or not all(isinstance(r, str) for r in raw_roles):
            raise PeopleArgsError(f"{where}.roles needs at least one role: any of {', '.join(OFFERED_ROLE_NAMES)}.")
        roles = list(dict.fromkeys(r.strip().lower() for r in raw_roles))
        try:
            edge_types_for(roles)
        except ValueError:
            raise PeopleArgsError(
                f"{where}.roles names a role that is not known: pass any of {', '.join(OFFERED_ROLE_NAMES)}."
            ) from None
        entries.append(_Entry(position=i, person=person, roles=roles))
    return entries


async def resolve_people_args(state: ChatState, people: list[dict] | None) -> PeopleArgs:
    """The ``filters.people`` clauses for ``people``, or the reply to give instead of searching.

    Raises:
        PeopleArgsError: ``people`` is malformed (before any lookup).
        ValueError: the run has no org (before any lookup).
        Exception: a lookup failed. Never answered as no match.
    """
    entries = parse_people_args(people)
    if not entries:
        return NO_PEOPLE
    if not _org_of(state):
        raise ValueError("org_id is required to resolve people")
    named = [e for e in entries if not e.is_self]
    shown: dict[int, list[list[dict[str, Any]]]] = {}
    context: EntityAccessContext | None = None
    if named:
        graph = state.get("graph_provider")
        if graph is None:
            raise ValueError("graph provider is required to resolve people")
        with _org_bound(_org_of(state)):
            context, readable = await asyncio.gather(load_entity_access_context(state), _readable_map(state))
            found = await asyncio.gather(*(_readable_people(state, graph, e, readable) for e in named))
        shown = dict(zip((e.position for e in named), found, strict=True))
    clauses: list[dict] = []
    for entry in entries:
        if entry.is_self:
            clauses.append({"roles": sorted(entry.roles), "self": True})
            continue
        groups = shown[entry.position]
        if len(groups) > 1:
            # It names people by the records they are linked to, and none of those is listed.
            note_unnamed(state)
            return PeopleArgs(clauses=None, reply=_ambiguous_reply(entry.position, groups))
        if not groups:
            return PeopleArgs(clauses=None, reply=_no_match_reply(state, entry.position, context))
        clauses.append({"roles": sorted(entry.roles), "ids": sorted({str(u["id"]) for u in groups[0]})})
    return PeopleArgs(clauses=clauses)


def _org_of(state: ChatState | None) -> str:
    """The run's org, as every knowledge tool reads it from its state (bound by the route that built the state)."""
    return str((state or {}).get("org_id") or "")


def _org_bound(org_id: str) -> AbstractContextManager[Any]:
    # As the search's people filter: on PostgreSQL every read is scoped to the bound org.
    return nullcontext() if org_context.bound_org_id() is not None else org_context.for_org(org_id, job="knowledge_tool.people")


def _self_user_id(state: ChatState) -> str:
    """Whom "me" and the people filter's own lookups are for: the search's ``people_self_user_id or caller or
    reader``."""
    return token_user_id_of(state) or caller_user_id_of(state.get("user_info")) or knowledge_user_id_of(state)


_NOTHING_READABLE = frozenset({Status.EMPTY_RESPONSE.value, Status.ACCESSIBLE_RECORDS_NOT_FOUND.value})


async def _readable_map(state: ChatState) -> dict[str, str]:
    """The reader-checked map (vrid -> record) the search reads under people, for this turn's scope and identities:
    the reader, bounded by the caller in an on-behalf run exactly as the search is. Empty when nothing is readable."""
    retrieval = state.get("retrieval_service")
    if retrieval is None:
        raise ValueError("retrieval service is required to resolve people")
    groups: dict[str, Any] = {**search_scope(state).to_filter_groups(), PEOPLE_FILTER_KEY: []}
    if (state.get("filters") or {}).get(STRICT_SCOPE_FILTER_KEY):
        groups[STRICT_SCOPE_FILTER_KEY] = True
    # ``people: []`` asks for the record-level scope with no people narrowing (``allowed_scope.is_record_level``).
    scope = await retrieval.allowed_scope(
        knowledge_user_id_of(state), _org_of(state), groups,
        caller_user_id=caller_user_id_of(state.get("user_info")), people_self_user_id=token_user_id_of(state),
    )
    # Only the reader-checked map decides (``Scope.checked``), never the enumerated ``accessible`` map, which can hold
    # a page the reader cannot open. An early answer is "nothing readable" only when it says nothing was reachable.
    if scope.early is not None:
        if scope.early.get("status") in _NOTHING_READABLE:
            return {}
        raise PermissionVerificationUnavailableError()
    if scope.checked is None:
        raise PermissionVerificationUnavailableError()
    checked = dict(scope.checked)
    caller = caller_user_id_of(state.get("user_info"))
    if checked and caller and caller != knowledge_user_id_of(state) and scope.publication_scope is None:
        # With publications off the record-level scope is the reader's alone, while the people search is bounded by
        # the caller's own check (copy and hit): the lookup is bounded the same way, so it never names a person known
        # only through a record the caller cannot read.
        try:
            checked = await retrieval._within_caller_access(checked, caller, _org_of(state), record_exact=True)
        except Exception as exc:
            raise PermissionVerificationUnavailableError() from exc
    return checked


async def _readable_people(
    state: ChatState, graph: Any, entry: _Entry, readable: dict[str, str],  # noqa: ANN401
) -> list[list[dict[str, Any]]]:
    """The people ``entry`` names, as groups (nodes sharing an email) of the nodes that are themselves linked by the
    roles to a record of ``readable``. The name is matched only among those nodes, in one read that starts at the
    readable records, so a node linked only to records the reader cannot read is neither shown, counted, used for a
    label, nor able to change which names match."""
    if not readable:
        return []
    nodes = await readable_people_named(
        graph, org_id=_org_of(state), query=entry.person, edge_types=edge_types_for(entry.roles), accessible=readable,
        match_email=Viewer.of_install().shows_member_email,
    )
    return _people(nodes)


async def author_ids_for(state: ChatState, people: list[dict] | None, author_roles: tuple[str, ...]) -> PeopleArgs:
    """``people`` for a listing that filters by author only: the clause's ``ids`` are the person's graph nodes.
    "me" is the token user's own nodes, as in the search. Every role must be one of ``author_roles``, and one entry is
    the most a listing can hold to (its authors match any, not every). The ids are never empty: a person with no node
    is refused, since an empty author list would list everyone."""
    entries = parse_people_args(people)
    if not entries:
        return NO_PEOPLE
    if len(entries) > 1:
        raise PeopleArgsError("navigate takes one person in people; use knowledgegraph__search to combine people.")
    entry = entries[0]
    if set(entry.roles) - set(author_roles):
        raise PeopleArgsError(
            f"navigate filters by {' or '.join(author_roles)} only; use knowledgegraph__search for other roles."
        )
    if not _org_of(state):
        raise ValueError("org_id is required to resolve people")
    if entry.is_self:
        with _org_bound(_org_of(state)):
            refs = await resolve_people_refs(
                state.get("graph_provider"), org_id=_org_of(state), user_id=_self_user_id(state),
                clauses=[{"roles": sorted(entry.roles), "self": True}],
            )
        ids = [*refs[0]["userIds"], *refs[0]["personIds"]] if refs else []
        resolved = PeopleArgs(clauses=[{"roles": sorted(entry.roles), "ids": ids}])
    else:
        resolved = await resolve_people_args(state, people)
    if resolved.reply is not None:
        return resolved
    ids = sorted({str(i) for c in resolved.clauses or () for i in c.get("ids", ()) if i and str(i).strip()})
    if not ids:
        raise PeopleArgsError("people[0].person names no one navigate can list records for.")
    return PeopleArgs(clauses=[{"roles": sorted(entry.roles), "ids": ids}])


def _ambiguous_reply(position: int, groups: list[list[dict[str, Any]]]) -> str:
    viewer = Viewer.of_install()
    lines = [f"Several people match people[{position}].person, so nothing was searched:"]
    labels = labels_for([_person(group) for group in groups[:_MAX_AMBIGUOUS_SHOWN]], viewer, handles=False)
    lines.extend(f"- {label}" for label in labels)
    if any(_members(group) for group in groups):
        lines.append(
            f"Call again with the email of the person meant in people[{position}].person."
            if viewer.shows_member_email else EMAILS_NOT_SHOWN
        )
    if any(not _members(group) for group in groups):
        lines.append(NO_EMAIL_TO_GIVE)
    return "\n".join(lines)


def _no_match_reply(state: ChatState, position: int, context: EntityAccessContext | None) -> str:
    text_tool = (
        "knowledgegraph__search_by_entities"
        if knowledge_graph_policy_in(state).search_by_entities
        else "knowledgegraph__search"
    )
    return " ".join(filter(None, (
        f"No readable records are linked by those roles to a person matching people[{position}].person, "
        "so nothing was searched. To find records whose text mentions the name, search without people "
        f"(or use {text_tool}).",
        limited_scope_note(context) if context is not None else "",
    )))


async def people_clauses_or_answer(state: ChatState, people: list[dict] | None) -> tuple[list[dict] | None, str | None]:
    """``(clauses, None)`` to search with, or ``(None, answer)``: the JSON a search tool returns instead, with no
    results. A reply is a success; a malformed argument or a failed lookup is an error."""
    try:
        resolved = await resolve_people_args(state, people)
    except PeopleArgsError as exc:
        return None, _answer("error", str(exc))
    except Exception as exc:  # an outage is never read as "no match"
        log_failure(logger, "knowledge_tool.people_lookup_failed", exc, include_error_text=False)
        return None, _answer("error", LOOKUP_FAILED_MSG)
    if resolved.reply is not None:
        return None, _answer("success", resolved.reply)
    return resolved.clauses, None


def _answer(status: str, message: str) -> str:
    # With no results, so knowledgegraph__summarize passes it on as it is instead of summarizing it.
    return json.dumps({"status": status, "message": message, "results": [], "result_count": 0})


def with_people_clauses(filters: dict[str, Any], clauses: list[dict] | None) -> dict[str, Any]:
    """``filters`` (a copy) with ``clauses`` ANDed to its ``people``: the turn's people and the tool's both hold."""
    if not clauses:
        return filters
    from app.services.graph_db.interface.graph_db_provider import PEOPLE_FILTER_KEY

    return {**filters, PEOPLE_FILTER_KEY: [*(filters.get(PEOPLE_FILTER_KEY) or []), *clauses]}


__all__ = [
    "MAX_PEOPLE_ARGS",
    "NO_PEOPLE",
    "PeopleArgs",
    "PeopleArgsError",
    "author_ids_for",
    "parse_people_args",
    "people_clauses_or_answer",
    "people_parameter",
    "resolve_people_args",
    "with_people_clauses",
]
