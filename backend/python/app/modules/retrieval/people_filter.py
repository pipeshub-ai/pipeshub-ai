"""Resolve a request's ``filters.people`` clauses into the records the caller may see that match them.

A clause names people (graph node ids, emails, or ``self``) and roles; a record matches it when one of those people
holds one of those roles on it. Clauses are ANDed. Every lookup is scoped to the token's org, and both the answer and
the "too broad" recount are cut to ``accessible``. The search passes the records the reader-side access check admitted
(``Scope.checked`` before any narrowing), never the enumerated map, which can hold a page the caller cannot open; so
neither a match nor "too broad" depends on a record the caller cannot read. The people themselves are never returned or
logged.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar

from app.config.constants.arangodb import CollectionNames
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.entity_filters import TOO_BROAD_MESSAGE
from app.modules.retrieval.entity_permissions import _person_ref
from app.modules.retrieval.person_roles import ROLE_NAMES, edge_types_for
from app.services.graph_db.common.utils import (
    ENTITY_CANDIDATE_SCAN_CAP,
    PERSON_ENTITY_TYPE,
    is_full_address,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Mapping

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

_USERS = CollectionNames.USERS.value
_PEOPLE = CollectionNames.PEOPLE.value
# Every node of one email in one org; an email naming more than this many is not a person.
_EMAIL_MATCH_LIMIT = 200
# Graph reads in flight at once for the per-id and per-email lookups: a request may name up to 100 ids and 100 emails,
# and the store's connection pool is shared by every org's requests.
_READ_CONCURRENCY = 8
# The characters a node key may hold on every store (ArangoDB's key rule is the narrowest). Any other id names no
# node, and must read as no match: sent to ArangoDB it is a request error, which would read as an outage.
_NODE_KEY = re.compile(r"[A-Za-z0-9_\-:.@()+,=;$!*'%]{1,254}")

Node = tuple[str, str]
_T = TypeVar("_T")


@dataclass(frozen=True)
class PeopleScope:
    """``virtual_ids`` is None when there is no people filter; otherwise the matching virtual record ids the caller may
    read (possibly none). ``error`` is set, and ``virtual_ids`` None, when the filter cannot be answered in full."""

    virtual_ids: frozenset[str] | None
    error: str | None = None


NO_PEOPLE_FILTER = PeopleScope(virtual_ids=None)


async def resolve_people_scope(
    graph_provider: IGraphDBProvider,
    *,
    org_id: str,
    user_id: str,
    clauses: list[dict],
    accessible: Mapping[str, str],
    reader_user_id: str | None = None,
) -> PeopleScope:
    """The virtual record ids of ``accessible`` (the caller's access-checked virtual record id -> record id map, see
    the module docstring) that every clause matches. ``clauses`` are validated (``filter_schema.validate_people_clauses``); ``user_id`` is the token's user,
    the only one ``self`` can name. ``reader_user_id`` (default: ``user_id``) is the user the search reads as: the
    "too broad" recount walks as them, inside ``accessible``. Their graph user must exist in the org, checked before
    any count, so "unavailable" never depends on how many records a person has.

    Raises:
        ValueError: ``org_id`` or ``user_id`` is empty, a clause is malformed or names an unknown role (all before any
            query).
        PermissionVerificationUnavailableError: a graph read failed. Never answered as no match.
    """
    if not org_id:
        raise ValueError("org_id is required to resolve a people filter")
    if not user_id:
        raise ValueError("user_id is required to resolve a people filter")
    # Checked before the empty test: a falsy non-list (``{}``, ``""``) is a malformed filter, not "no filter".
    if not isinstance(clauses, list):
        raise ValueError("people clauses must be a list")
    if not clauses:
        return NO_PEOPLE_FILTER
    _check_clauses(clauses)
    edge_types = [edge_types_for(clause["roles"]) for clause in clauses]
    if not accessible:
        return PeopleScope(virtual_ids=frozenset())
    try:
        return await _Resolver(graph_provider, org_id, user_id, accessible, reader_user_id).resolve(clauses, edge_types)
    except PermissionVerificationUnavailableError:
        raise
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc


async def resolve_people_refs(
    graph_provider: IGraphDBProvider, *, org_id: str, user_id: str, clauses: list[dict],
) -> list[dict[str, Any]] | None:
    """One person ref per clause (``_person_ref``: the clause's user and person nodes of ``org_id`` and its edge types),
    in clause order, for the stores' people predicates. None when a clause names no one in the org: no record matches.
    ``user_id`` is the token's user, the only one ``self`` can name. An id or email of another org names no one.

    Raises:
        ValueError: ``org_id`` or ``user_id`` is empty, or a clause is malformed (before any read).
        PermissionVerificationUnavailableError: a graph read failed. Never answered as no one.
    """
    if not org_id:
        raise ValueError("org_id is required to resolve a people filter")
    if not user_id:
        raise ValueError("user_id is required to resolve a people filter")
    if not isinstance(clauses, list) or not clauses:
        raise ValueError("people clauses must be a non-empty list")
    _check_clauses(clauses)
    edge_types = [edge_types_for(clause["roles"]) for clause in clauses]
    try:
        nodes = await _Resolver(graph_provider, org_id, user_id, {})._clause_nodes(clauses)
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc
    if not all(nodes):
        return None
    return [_person_ref(n, e) for n, e in zip(nodes, edge_types, strict=True)]


async def readable_people_named(
    graph_provider: IGraphDBProvider,
    *,
    org_id: str,
    query: str,
    edge_types: list[str],
    accessible: Mapping[str, str],
) -> list[dict[str, Any]]:
    """The user and person nodes ``query`` names that are linked by ``edge_types`` to a record of ``accessible`` (the
    reader-checked map, see the module docstring), as ``{"id", "collection", "fullName", "email"}``.

    The name rules are ``find_users`` / ``find_people``'s: lower-cased, spaces collapsed; a user by email, full name or
    first + last name equal to it, else (3+ characters) by full name, a word of it or the email's local part starting
    with it, with every user of a matched email; a person by full name or first + last name equal to it, else by full
    name or a word of it starting with it, and by email only when ``query`` is one whole address. They are applied only
    to nodes linked to a readable record (``find_people_linked_to_records``), never before: so "equal" or "starts with",
    and who matches at all, never depend on a node known only through records the reader cannot read, and there is no
    cap. Ordered by collection, then id.

    Raises:
        ValueError: ``org_id`` is empty (before any read).
        PermissionVerificationUnavailableError: the read failed. Never answered as "no one".
    """
    if not org_id:
        raise ValueError("org_id is required to resolve a people filter")
    wanted = " ".join((query or "").split()).lower()
    if not wanted or not accessible:
        return []
    fragment = wanted if "@" in wanted else wanted.split(" ")[0]
    record_ids = sorted(set(accessible.values()))

    async def linked(text: str) -> list[dict[str, Any]]:
        try:
            rows = await graph_provider.find_people_linked_to_records(
                org_id, text, record_ids=record_ids, edge_types=list(edge_types),
            )
        except Exception as exc:
            raise PermissionVerificationUnavailableError() from exc
        return [r for r in rows if r.get("id")]

    rows = await linked(fragment)
    users = [r for r in rows if r.get("collection") == _USERS]
    people = [r for r in rows if r.get("collection") == _PEOPLE]
    named = _named_users(users, wanted)
    # Every readable user of a matched email, also one whose name and email lack the fragment (one more read each).
    others = sorted({e for e in map(_email, named) if e and fragment not in e})
    if others:
        extra = await asyncio.gather(*(linked(e) for e in others))
        seen = {r["id"] for r in named}
        for email, found in zip(others, extra, strict=True):
            for r in found:
                if r.get("collection") == _USERS and _email(r) == email and r["id"] not in seen:
                    seen.add(r["id"])
                    named.append(r)
        named.sort(key=lambda r: str(r["id"]))
    hits = named + _named_persons(people, wanted)
    return [
        {"id": str(r["id"]), "collection": r["collection"], "fullName": r.get("fullName"), "email": r.get("email")}
        for r in hits
    ]


def _words(text: object) -> str:
    return " ".join(str(text or "").lower().split())


def _exact_or_prefix(rows: list[dict[str, Any]], exact: Any, prefix: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    hits = [r for r in rows if exact(r)]
    return hits or [r for r in rows if prefix(r)]


def _named_users(rows: list[dict[str, Any]], wanted: str) -> list[dict[str, Any]]:
    if "@" in wanted:
        return [r for r in rows if _email(r) == wanted]

    def exact(r: dict[str, Any]) -> bool:
        return wanted in (_email(r), _words(r.get("fullName")), _words(f"{r.get('firstName') or ''} {r.get('lastName') or ''}"))

    def prefix(r: dict[str, Any]) -> bool:
        name = _words(r.get("fullName"))
        return len(wanted) >= 3 and (
            name.startswith(wanted) or any(w.startswith(wanted) for w in name.split(" "))
            or _email(r).split("@")[0].startswith(wanted)
        )

    hits = _exact_or_prefix(rows, exact, prefix)
    emails = {_email(r) for r in hits} - {""}
    ids = {r["id"] for r in hits}
    return [r for r in rows if r["id"] in ids or _email(r) in emails]


def _named_persons(rows: list[dict[str, Any]], wanted: str) -> list[dict[str, Any]]:
    if "@" in wanted:
        return [r for r in rows if is_full_address(wanted) and _email(r) == wanted]

    def exact(r: dict[str, Any]) -> bool:
        return wanted in (_words(r.get("fullName")), _words(f"{r.get('firstName') or ''} {r.get('lastName') or ''}"))

    def prefix(r: dict[str, Any]) -> bool:
        name = _words(r.get("fullName"))
        return len(wanted) >= 3 and (name.startswith(wanted) or any(w.startswith(wanted) for w in name.split(" ")))

    return _exact_or_prefix(rows, exact, prefix)


async def readable_person_nodes(
    graph_provider: IGraphDBProvider,
    *,
    org_id: str,
    user_id: str,
    nodes: list[Node],
    edge_types: list[str],
    accessible: Mapping[str, str],
) -> set[Node]:
    """The ``nodes`` (user or person, each on its own: not widened by email) linked by ``edge_types`` to a record of
    ``accessible``, the reader-checked map a search with people reads (see the module docstring). Decided from that
    side only: a node's records outside ``accessible`` neither show nor hide it, and a node with at least the scan cap
    of readable matches counts as linked. ``user_id`` is the reader: the recount at the scan cap walks as them, and
    their graph user must exist in the org (checked before any count).

    Raises:
        ValueError: ``org_id`` or ``user_id`` is empty (before any read).
        PermissionVerificationUnavailableError: a graph read failed. Never answered as "not linked".
    """
    if not org_id:
        raise ValueError("org_id is required to resolve a people filter")
    if not user_id:
        raise ValueError("user_id is required to resolve a people filter")
    wanted = list(dict.fromkeys(n for n in nodes if n[1]))
    if not wanted or not accessible:
        return set()
    resolver = _Resolver(graph_provider, org_id, user_id, accessible)
    try:
        await resolver._reader_key()
        connector_ids = await resolver._connector_ids()
        if not connector_ids:
            return set()
        found = await asyncio.gather(*(
            resolver._bounded(resolver._matches({**_person_ref([node], edge_types), "connectorIds": connector_ids}))
            for node in wanted
        ))
    except PermissionVerificationUnavailableError:
        raise
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc
    # None: at least the scan cap of matches inside ``accessible``, so linked.
    return {node for node, matched in zip(wanted, found, strict=True) if matched is None or matched}


class _Resolver:
    def __init__(
        self, graph: IGraphDBProvider, org_id: str, user_id: str, accessible: Mapping[str, str],
        reader_user_id: str | None = None,
    ) -> None:
        self.graph, self.org_id, self.user_id, self.accessible = graph, org_id, user_id, accessible
        self.reader_user_id = reader_user_id or user_id
        self._caller: tuple[str | None, str] | None = None
        self._reader: str | None = None
        self._users: dict[str, tuple[str | None, str]] = {}
        self._slots = asyncio.Semaphore(_READ_CONCURRENCY)

    async def _bounded(self, read: Awaitable[_T]) -> _T:
        async with self._slots:
            return await read

    async def resolve(self, clauses: list[dict], edge_types: list[list[str]]) -> PeopleScope:
        await self._reader_key()
        nodes = await self._clause_nodes(clauses)
        if not all(nodes):
            return PeopleScope(virtual_ids=frozenset())
        connector_ids = await self._connector_ids()
        if not connector_ids:
            return PeopleScope(virtual_ids=frozenset())
        matches = await asyncio.gather(
            *(self._matches({**_person_ref(n, e), "connectorIds": connector_ids}) for n, e in zip(nodes, edge_types, strict=True))
        )
        if any(m is not None and not m for m in matches):
            return PeopleScope(virtual_ids=frozenset())
        if any(m is None for m in matches):
            return PeopleScope(virtual_ids=None, error=TOO_BROAD_MESSAGE)
        return PeopleScope(virtual_ids=frozenset.intersection(*matches))

    async def _clause_nodes(self, clauses: list[dict]) -> list[set[Node]]:
        """Each clause's nodes: its ids, its emails and (for ``self``) the token's user, each widened to the org's
        nodes of the same email. Every id, email and the caller are read once for all clauses."""
        ids = list(dict.fromkeys(i for c in clauses for i in c.get("ids") or () if isinstance(i, str) and _NODE_KEY.fullmatch(i)))
        wants_self = any(c.get("self") is True for c in clauses)
        id_docs, caller = await asyncio.gather(self._id_docs(ids), self._read_caller() if wants_self else _nobody())
        if wants_self:
            self._caller = caller
        emails = {_email(doc) for doc in id_docs.values()} | {e.strip().lower() for c in clauses for e in c.get("emails") or ()}
        emails |= {caller[1]} if caller[0] else set()
        emails.discard("")
        ordered = sorted(emails)
        by_email = dict(zip(ordered, await asyncio.gather(*(self._email_nodes(e) for e in ordered)), strict=True))
        out = []
        for clause in clauses:
            found: set[Node] = set()
            for i in clause.get("ids") or ():
                for node in ((_USERS, i), (_PEOPLE, i)):
                    if node in id_docs:
                        found |= {node} | by_email.get(_email(id_docs[node]), set())
            for e in clause.get("emails") or ():
                found |= by_email.get(e.strip().lower(), set())
            if clause.get("self") is True and caller[0]:
                found |= {(_USERS, caller[0])} | by_email.get(caller[1], set())
            out.append(found)
        return out

    async def _id_docs(self, ids: list[str]) -> dict[Node, dict[str, Any]]:
        """The user and person nodes of the org with these ids."""
        wanted = [(coll, i) for i in ids for coll in (_USERS, _PEOPLE)]
        docs = await asyncio.gather(*(self._bounded(self.graph.get_document(i, coll, raise_on_error=True)) for coll, i in wanted))
        # An id of another org is no one here, whatever the store answered.
        return {node: doc for node, doc in zip(wanted, docs, strict=True) if doc and doc.get("orgId") == self.org_id}

    async def _email_nodes(self, email: str) -> set[Node]:
        """The org's user and person nodes whose email is ``email`` (lower-cased)."""
        users, people = await asyncio.gather(
            self._bounded(self.graph.find_users(self.org_id, email, limit=_EMAIL_MATCH_LIMIT)),
            self._bounded(self.graph.find_people(self.org_id, email, limit=_EMAIL_MATCH_LIMIT)),
        )
        # The lookups also match names and prefixes; only the whole address, any case, is the same person.
        return {(_USERS, u["id"]) for u in users if u.get("id") and _email(u) == email} | {
            (_PEOPLE, p["id"]) for p in people if p.get("id") and _email(p) == email
        }

    async def _read_caller(self) -> tuple[str | None, str]:
        """The token user's graph key and email in this org, or (None, "") when the org has no such user."""
        return await self._read_user(self.user_id)

    async def _read_user(self, user_id: str) -> tuple[str | None, str]:
        """A user's graph key and email in this org, read once per resolver."""
        if user_id not in self._users:
            user = await self.graph.get_user_by_user_id(user_id, raise_on_error=True, org_id=self.org_id)
            key = (user.get("_key") or user.get("id")) if user and user.get("orgId") == self.org_id else None
            self._users[user_id] = (str(key), _email(user)) if key else (None, "")
        return self._users[user_id]

    async def _reader_key(self) -> str:
        """The reader's graph key in this org, read once. No such user is an outage, whatever is counted after."""
        if self._reader is None:
            key, _ = await self._read_user(self.reader_user_id)
            if key is None:
                raise PermissionVerificationUnavailableError()
            self._reader = key
        return self._reader

    async def _connector_ids(self) -> list[str]:
        # The connector gate of the candidate query is not the access check: ``accessible`` is. So every connector of
        # the org is named, and a record of any of them that the caller cannot read is dropped below.
        apps = await self.graph.get_org_apps(self.org_id, active_only=False, raise_on_error=True)
        return sorted({str(a.get("_key") or a.get("id")) for a in apps or () if a.get("_key") or a.get("id")})

    async def _matches(self, ref: dict[str, Any]) -> frozenset[str] | None:
        """The ref's virtual record ids inside ``accessible``, or None when its matches there reach the scan cap. At the
        cap counts as too broad: one scan cannot tell exactly the cap from more, and a cut list would drop matches."""
        key = (PERSON_ENTITY_TYPE, ref["id"])
        found = await self.graph.get_entity_candidate_records([ref], self.org_id, limit_per_entity=ENTITY_CANDIDATE_SCAN_CAP)
        rows = found.get(key)
        if rows is None:
            raise PermissionVerificationUnavailableError()
        if getattr(rows, "capped", False):
            # Cut across the whole org: count again within the reader-checked records, walking as the reader (never
            # the token's user, who may read other records or have no graph user).
            within = [{"apps": [], "groups": [], "records": sorted(set(self.accessible.values()))}]
            found = await self.graph.get_permitted_entity_records(
                [ref], self.org_id, await self._reader_key(), app_level_connector_ids=ref["connectorIds"],
                limit_per_entity=ENTITY_CANDIDATE_SCAN_CAP, window=ENTITY_CANDIDATE_SCAN_CAP, within=within,
            )
            rows = found.get(key)
            if rows is None:
                raise PermissionVerificationUnavailableError()
            if getattr(rows, "capped", False):
                return None
        # A virtual record id counts only through the record the caller reads it by: another copy of the same
        # content, in a place they cannot read, is not theirs to match.
        return frozenset(
            vid for row in rows
            if (vid := str(row.get("virtualRecordId") or "")) and self.accessible.get(vid) == row.get("_key")
        )


def _check_clauses(clauses: object) -> None:
    """Refuse a malformed clause list as the caller's error, before any read: a shape the store cannot take must not
    surface as an outage. The messages name the clause, never a value."""
    if not isinstance(clauses, list):
        raise ValueError("people clauses must be a list")
    for n, clause in enumerate(clauses):
        if not isinstance(clause, dict):
            raise ValueError(f"people clause {n} must be an object")
        roles = clause.get("roles")
        if not isinstance(roles, list) or not roles or not all(isinstance(r, str) for r in roles):
            raise ValueError(f"people clause {n} needs a non-empty list of roles")
        if not all(r in ROLE_NAMES for r in roles):
            raise ValueError(f"people clause {n} names a role that is not known")
        for key in ("ids", "emails"):
            values = clause.get(key, [])
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise ValueError(f"people clause {n}: {key} must be a list of strings")
        if not isinstance(clause.get("self", False), bool):
            raise ValueError(f"people clause {n}: self must be true or false")
        if not (clause.get("ids") or clause.get("emails") or clause.get("self") is True):
            raise ValueError(f"people clause {n} names no one: it needs ids, emails or self")


async def _nobody() -> tuple[str | None, str]:
    return None, ""


def _email(doc: dict[str, Any]) -> str:
    return str(doc.get("email") or "").strip().lower()


__all__ = [
    "NO_PEOPLE_FILTER", "PeopleScope", "readable_people_named", "readable_person_nodes", "resolve_people_refs",
    "resolve_people_scope",
]
