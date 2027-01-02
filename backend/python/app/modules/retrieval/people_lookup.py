"""The people the caller may pick in a people filter before any question is asked (``GET /search/people``), for the
chat composer and for the Knowledge listing's Author filter.

The read never enumerates what the caller can read: the directory is read by the name's text (``find_named_nodes``,
the same match ``find_people_linked_to_records`` makes), page by page, with the members that share a named member's
email (``find_nodes_by_emails``, page by page). Those reads cost no access check. A node is listed only when it links by one of the
asked roles to a record the caller can read (``entity_permissions.probe_any_readable``: any such record decides, over
all of the node's records however many). The name rules of the people filter (``people_filter._named_users`` and
``_named_persons``: an exact name or email before a prefix, from 3 characters, every user of a matched email) apply
to readable nodes only, so the nodes an exact rule names are probed first. The rest are probed in the answer's order
(the caller first, then by name and id), one whole person at a time, and the probing stops once ``limit`` people are
listed ahead of every person not yet probed (``_Walk``). So who is listed, and in what order, is the answer of the
same world with every record the caller cannot read deleted, and the cost follows the people listed, not the people
the name matches. No count of anything the caller cannot read is taken: only the deadline (``DEADLINE_SECONDS``, one
for the whole lookup) stops it, and then the lookup fails with the generic "try again" error, never a part of the list.

With no name asked, ``lookup_recent_people`` lists the people who wrote the caller's most recent readable records:
the candidate records of the caller's apps, paged newest first by a keyset on (sort time, id)
(``get_recent_record_keys``: sorted in the store before the page limit, each record on exactly one page), each kept
only when the same access check admits it (``admitted_node_ids``), until ``RECENT_RECORD_SCAN`` readable records are
held or the records end (a record the caller cannot read never takes a place, so it can neither add nor remove a
person). Their author or last editor is read for the admitted records only (``get_records_people_summary``), grouped
as ``_people`` groups them, and each group kept only through the nodes ``_readable`` decides. So every person listed is
one the caller would get by typing their exact email, and the order (a person's newest admitted record, then the listed
name and id) depends on records and nodes the caller can read alone. A store that does not serve the scan lists no one
but the caller. No count of anything the caller cannot read is taken: only the deadline stops it, as undecided.


Shortcut: on Neo4j and ArangoDB each page is an unindexed Top-N over the caller's candidate records; past ~30k newer
records the deadline answers 503; upgrade with an indexed stored sort time. PostgreSQL has one (``graph.record_status``).
"""
from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.ops.people import _members, _people
from app.config.constants.arangodb import CollectionNames
from app.config.constants.service_accounts import is_a_service_account
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.entity_permissions import (
    PERSON_ENTITY_TYPE,
    EntityAccessContext,
    EntityAccessError,
    _person_ref,
    admitted_node_ids,
    probe_any_readable,
)
from app.modules.retrieval.people_filter import (
    _email,
    _words,
)
from app.modules.retrieval.person_identity import is_address
from app.modules.retrieval.person_roles import edge_types_for
from app.modules.retrieval.selection_scope import candidate_filters
from app.services.graph_db.common.utils import is_full_address
from app.utils.user_lookup import is_live_identity

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

MIN_QUERY_CHARS = 2
MAX_LIMIT = 20
# One deadline for the whole lookup: the directory pages, the email reads and the probe. Past it the lookup fails.
DEADLINE_SECONDS = 3.0
DIRECTORY_PAGE = 1000
# Addresses asked of the store in one read when the people listed widen to every user of their email, and the users
# read per page of that read.
EMAILS_PER_READ = 200
EMAIL_PAGE = 1000
# The readable records an empty name reads, newest first: the list is the authors of these, so a stop at this bound is
# the whole answer, never a part of a larger one. Only records the access check admits count towards it.
RECENT_RECORD_SCAN = 500
# Candidate records read per page (doubling up to the maximum) before the access check decides them.
RECENT_PAGE = RECENT_RECORD_SCAN
RECENT_PAGE_MAX = 4000
# Nodes read for the authors of those records (their email mates included); past it the lookup is undecided.
RECENT_NODE_READ = 2000

_USERS = CollectionNames.USERS.value
_PEOPLE = CollectionNames.PEOPLE.value


class PeopleLookupUndecided(PermissionVerificationUnavailableError):
    """The lookup could not decide every node the name may name before the deadline.
    Answered as the generic "try again" error, never as no one or as a part of the list."""


def narrowed(context: EntityAccessContext, connector_ids: Iterable[str] | None) -> EntityAccessContext:
    """``context`` kept to ``connector_ids`` (apps or collections) when given: a narrowing only, an id the caller does
    not reach adds nothing. One that is not listed by name adds nothing either, like an id that names no app."""
    if connector_ids is None:
        return context
    from dataclasses import replace

    keep = frozenset(c for c in connector_ids if c)
    return replace(
        context,
        app_level_app_ids=context.app_level_app_ids & keep,
        record_level_app_ids=context.record_level_app_ids & keep,
        by_record_app_ids=frozenset(context.listed_by_name(context.by_record_app_ids & keep)),
    )


async def lookup_readable_people(
    graph_provider: IGraphDBProvider,
    context: EntityAccessContext,
    *,
    q: str,
    roles: tuple[str, ...],
    limit: int,
    caller_nodes: list[tuple[str, str]],
) -> list[dict[str, Any]]:
    """``[{id, name, isCurrentUser}]`` of the people ``q`` names (a name prefix, or a whole email) who are linked by
    one of ``roles`` to a record the caller can read inside ``context``: the caller first, then by name; at most
    ``limit``. Empty when no one is, or when ``q`` is shorter than ``MIN_QUERY_CHARS``. A lookup that cannot decide
    every person it could list raises rather than answer in part.

    ``caller_nodes`` are the caller's own ``(collection, id)`` nodes, which mark ``isCurrentUser``.

    Raises:
        ValueError: the context has no org (before any read).
        PermissionVerificationUnavailableError: a graph read or the access check failed. Never read as "no one".
        PeopleLookupUndecided: the deadline left a person undecided.
    """
    if not context.org_id:
        raise ValueError("A people lookup needs an org")
    asked = " ".join((q or "").split())
    if len(asked) < MIN_QUERY_CHARS or not context.app_ids:
        return []
    deadline = time.monotonic() + DEADLINE_SECONDS
    wanted = asked.lower()
    walk = _Walk(graph_provider, context, wanted, edge_types_for(roles), set(caller_nodes), deadline)
    return await walk.first(max(1, min(limit, MAX_LIMIT)))


async def lookup_recent_people(
    graph_provider: IGraphDBProvider,
    context: EntityAccessContext,
    *,
    roles: tuple[str, ...],
    limit: int,
    caller_nodes: list[tuple[str, str]],
    caller: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """``caller`` (``{id, name, isCurrentUser}``, when they have a name) first, then the people linked by one of
    ``roles`` to the caller's most recent readable records, newest first (see the module docstring); at most ``limit``
    in all. Each is a person ``lookup_readable_people`` lists for their exact email in the same ``context``.

    Raises:
        ValueError: the context has no org (before any read).
        PermissionVerificationUnavailableError: a graph read or the access check failed. Never read as "no one".
        PeopleLookupUndecided: the deadline left the answer undecided.
    """
    if not context.org_id:
        raise ValueError("A people lookup needs an org")
    head = [caller] if caller else []
    need = max(1, min(limit, MAX_LIMIT)) - len(head)
    if need <= 0 or not context.app_ids:
        return head[:max(1, min(limit, MAX_LIMIT))]
    if not graph_provider.serves("get_recent_record_keys"):
        # A store that cannot scan the caller's records lists the caller alone, as an empty name always did.
        return head
    deadline = time.monotonic() + DEADLINE_SECONDS
    mine, edge_types = set(caller_nodes), edge_types_for(roles)
    org = context.org_id
    stamp = await _recent_readable_records(graph_provider, context, deadline)
    if not stamp:
        return head
    summary = await _within_deadline(graph_provider.get_records_people_summary(
        list(stamp), org, author_edges=edge_types, modifier_edges=[], name_from_email=True), deadline)
    newest: dict[tuple[str, str], int] = {}
    # The name the summary chose for a node (full name, else first and last name; a member's email at most): the
    # node read below gives the full name only.
    summary_name: dict[tuple[str, str], str] = {}
    for record_id, roles_of in summary.items():
        person = (roles_of or {}).get("author")
        if person and record_id in stamp and person.get("id") and person.get("collection") in (_USERS, _PEOPLE):
            node_key = (person["collection"], str(person["id"]))
            newest[node_key] = max(newest.get(node_key, stamp[record_id]), stamp[record_id])
            if person.get("name"):
                summary_name[node_key] = person["name"]
    if not newest:
        return head
    wanted = sorted({i for _, i in newest})
    nodes = await _within_deadline(graph_provider.get_person_nodes(org, wanted, limit=RECENT_NODE_READ), deadline)
    if len(nodes) >= RECENT_NODE_READ:
        raise PeopleLookupUndecided()
    rows = [{"id": str(n["id"]), "collection": n["collection"], "email": n.get("email"),
             "fullName": n.get("name") or summary_name.get((n["collection"], str(n["id"])))}
            for n in nodes if n.get("id") and n.get("collection") in (_USERS, _PEOPLE)]
    # The asked nodes (an id may exist in both collections) and the nodes that share an email with one of them.
    asked = {(c, i) for c, i in newest}
    emails = {_people_key(r) for r in rows if (r["collection"], r["id"]) in asked and (r.get("email") or "").strip()}
    rows = [r for r in rows if (r["collection"], r["id"]) in asked or _people_key(r) in emails]
    # Groups come in order of their newest admitted record only: no name, and no node the caller cannot see through a
    # readable record, takes part in who is read next.
    groups = []
    for people in _people(rows):
        if any((r["collection"], r["id"]) in mine for r in people):
            continue
        at = max((newest.get((r["collection"], r["id"]), 0) for r in people), default=0)
        groups.append((-at, min(r["id"] for r in people), people))
    groups.sort(key=lambda g: g[:2])
    listed: list[tuple[int, dict[str, Any]]] = []
    at, batch = 0, need
    while at < len(groups):
        ranked = sorted(listed, key=lambda t: (t[0], t[1]["name"].casefold(), t[1]["id"]))
        # Every group that ties with the last person wanted is read too, so the cut is the answer's own.
        if len(ranked) >= need and groups[at][0] > ranked[need - 1][0]:
            break
        take = groups[at:at + batch]
        at, batch = at + len(take), batch * 2
        readable = {(r["collection"], r["id"]) for r in await _readable(
            graph_provider, context, [r for g in take for r in g[2]], edge_types, deadline)}
        for neg, _id, people in take:
            seen = [r for r in people if (r["collection"], r["id"]) in readable]
            entry = _entry(seen, mine) if seen else None
            if entry is not None:
                listed.append((neg, entry))
    listed.sort(key=lambda t: (t[0], t[1]["name"].casefold(), t[1]["id"]))
    return [*head, *(entry for _, entry in listed[:need])]


async def _recent_readable_records(
    graph: IGraphDBProvider, context: EntityAccessContext, deadline: float,
) -> dict[str, int]:
    """``{record id: source time}`` of the caller's newest ``RECENT_RECORD_SCAN`` readable records (fewer when they run
    out), newest first. The bound counts readable records only: a record the caller cannot read never takes a place.

    The candidates are paged by a keyset on ``(sort time, id)`` (``get_recent_record_keys``): the store sorts before it
    cuts, every record lands on exactly one page (an undated record by its updated time), and no page can come back
    capped. Each page is decided by the access check in order; the reads stop at 500 readable records or when no
    record sorts after the last page. Only the deadline (undecided, as in the typed lookup) stops it otherwise."""
    stamp: dict[str, int] = {}
    after: tuple[int, str] | None = None
    page = RECENT_PAGE
    while True:
        keys = await _within_deadline(graph.get_recent_record_keys(
            context.org_id, connector_ids=sorted(context.app_ids), limit=page, after=after,
            within=candidate_filters(context.row_scopes), timeout_seconds=max(0.0, deadline - time.monotonic()),
        ), deadline)
        if keys:
            admitted = await _within_deadline(admitted_node_ids(graph, context, (k.id for k in keys)), deadline)
            for k in keys:
                if k.id in admitted and len(stamp) < RECENT_RECORD_SCAN:
                    stamp[k.id] = k.sort_ts
        if len(stamp) >= RECENT_RECORD_SCAN or len(keys) < page:
            return stamp
        after = (keys[-1].sort_ts, keys[-1].id)
        page = min(page * 2, RECENT_PAGE_MAX)


class _Walk:
    """The answer's people decided in the answer's order, stopping once ``limit`` are listed ahead of every person
    not yet decided.

    The directory is read by the name's text (every page; reading costs no probe). The people filter's name rules
    give an exact hit before a prefix hit, so every node an exact rule names is probed first, which fixes the rule
    for the rest. The nodes the rule can name are then grouped as ``_people`` groups them (one email, one person),
    with the members that share a named member's email (read by email, also before any probe), and each group gets a
    lower bound of the place it could take in the answer: the caller first, then the smallest name and id any of its
    nodes could give it. Groups are probed in that order, whole groups at a time, in batches that double. The walk
    stops when ``limit`` people are listed and the last of them sorts before the bound of the next group, so a group
    it never probed could not have been listed: the answer is the first ``limit`` of the answer over every node,
    the same with every record the caller cannot read deleted. Only the deadline stops it otherwise.
    """

    def __init__(self, graph: IGraphDBProvider, context: EntityAccessContext, wanted: str, edge_types: list[str],
                 mine: set[tuple[str, str]], deadline: float) -> None:
        self.graph, self.context, self.wanted, self.edge_types = graph, context, wanted, edge_types
        self.mine, self.deadline = mine, deadline
        self.readable: dict[tuple[str, str], bool] = {}

    async def first(self, limit: int) -> list[dict[str, Any]]:
        users, persons = await self._candidates()
        await self._decide([r for r in users if _user_exact(r, self.wanted)]
                           + [r for r in persons if _person_exact(r, self.wanted)])
        user_rule = _user_exact if any(self._is(r) for r in users if _user_exact(r, self.wanted)) else _user_prefix
        person_rule = (_person_exact if any(self._is(r) for r in persons if _person_exact(r, self.wanted))
                       else _person_prefix)
        hit_users = [r for r in users if user_rule(r, self.wanted)]
        hit_persons = [r for r in persons if person_rule(r, self.wanted)]
        groups = _groups(hit_users, hit_persons, await self._sharers(hit_users))
        order = sorted((g for g in groups if g.bound(self.mine) is not None), key=lambda g: g.bound(self.mine))
        done: list[_Group] = []
        shown: list[dict[str, Any]] = []
        at, batch = 0, limit
        while at < len(order):
            take = order[at:at + batch]
            await self._decide([r for g in take for r in g.nodes])
            done += take
            at, batch = at + len(take), batch * 2
            shown = self._entries(done, user_rule, person_rule)
            if at < len(order) and len(shown) >= limit and _key(shown[limit - 1]) < order[at].bound(self.mine):
                break
        return shown[:limit]

    def _is(self, r: dict[str, Any]) -> bool:
        return self.readable.get((r["collection"], str(r["id"])), False)

    def _entries(self, groups: list[_Group], user_rule: Any, person_rule: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        """The answer over the decided groups' readable nodes, with the rule the exact probe fixed."""
        nodes = {(r["collection"], str(r["id"])): r for g in groups for r in g.nodes if self._is(r)}
        users = sorted((r for r in nodes.values() if r["collection"] == _USERS), key=lambda r: str(r["id"]))
        hits = [r for r in users if user_rule(r, self.wanted)]
        emails, ids = {_email(r) for r in hits} - {""}, {r["id"] for r in hits}
        rows = [r for r in users if r["id"] in ids or _email(r) in emails]
        rows += sorted((r for r in nodes.values() if r["collection"] == _PEOPLE and person_rule(r, self.wanted)),
                       key=lambda r: str(r["id"]))
        listed = [{"id": str(r["id"]), "collection": r["collection"], "fullName": r.get("fullName"),
                   "email": r.get("email")} for r in rows]
        shown = [entry for group in _people(listed) if (entry := _entry(group, self.mine)) is not None]
        # The cut comes after the access check, so a readable person is never dropped for people the caller cannot see.
        return sorted(shown, key=_key)

    async def _candidates(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Every user and person node any reading of the name rules could name, read page by page."""
        fragment = self.wanted if "@" in self.wanted else self.wanted.split(" ")[0]
        seen: dict[tuple[str, str], dict[str, Any]] = {}
        after: tuple[str, str] | None = None
        while True:
            page, after = await _directory_page(self.graph, self.context.org_id, fragment, after, self.deadline)
            for r in page:
                named = ((_user_exact(r, self.wanted) or _user_prefix(r, self.wanted)) if r["collection"] == _USERS
                         else (_person_exact(r, self.wanted) or _person_prefix(r, self.wanted)))
                if named:
                    seen[(r["collection"], str(r["id"]))] = r
            if after is None:
                break
        nodes = list(seen.values())
        return [r for r in nodes if r["collection"] == _USERS], [r for r in nodes if r["collection"] == _PEOPLE]

    async def _sharers(self, hit_users: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        """The members holding each address a user the rule names holds (also those the name does not name),
        ``EMAILS_PER_READ`` addresses a read, page by page."""
        emails = sorted({_email(r) for r in hit_users} - {""})
        out: dict[str, list[dict[str, Any]]] = {}
        for start in range(0, len(emails), EMAILS_PER_READ):
            chunk, last = set(emails[start:start + EMAILS_PER_READ]), None
            while True:
                page, last = await _users_by_emails(self.graph, self.context.org_id, sorted(chunk), last,
                                                    self.deadline)
                for r in page:
                    if _email(r) in chunk:
                        out.setdefault(_email(r), []).append(r)
                if last is None:
                    break
        return out

    async def _decide(self, nodes: list[dict[str, Any]]) -> None:
        """Probe the ``nodes`` not decided yet. No count of the nodes decided ends the lookup: which nodes a batch
        decides depends on the outsiders the name also names, which the world without unreadable records lacks."""
        todo = list({(r["collection"], str(r["id"])): r for r in nodes
                     if (r["collection"], str(r["id"])) not in self.readable}.values())
        found = await _readable(self.graph, self.context, todo, self.edge_types, self.deadline)
        for r in todo:
            self.readable[(r["collection"], str(r["id"]))] = False
        for r in found:
            self.readable[(r["collection"], str(r["id"]))] = True


class _Group:
    """The nodes that can make up one listed person: every node of one ``_people`` key, and the members sharing the
    address of a named member."""

    def __init__(self) -> None:
        self.nodes: list[dict[str, Any]] = []
        self.keys: set[tuple[str, str]] = set()
        self._bound: tuple[bool, str, str] | None = None
        self._set = False

    def bound(self, mine: set[tuple[str, str]]) -> tuple[bool, str, str] | None:
        """A key no listing of this group sorts before (``_key``): the caller first, then the smallest name any node
        could give it (``_entry``: a full name, or a member's email), then the smallest id. None when no node can
        name it, so it is never listed."""
        if not self._set:
            names = [n.casefold() for r in self.nodes for n in (
                (r.get("fullName") or "").strip(),
                (r.get("email") or "") if r["collection"] == _USERS else "") if n]
            ids = [str(r["id"]) for r in self.nodes]
            current = any((r["collection"], r["id"]) in mine or (r["collection"], str(r["id"])) in mine
                          for r in self.nodes)
            self._bound = (not current, min(names), min(ids)) if names else None
            self._set = True
        return self._bound


def _groups(hit_users: list[dict[str, Any]], hit_persons: list[dict[str, Any]],
            sharers: dict[str, list[dict[str, Any]]]) -> list[_Group]:
    """The named nodes and their sharers by ``_people``'s key; a sharer whose key differs from its named member's
    (case folding beyond lower case) joins that member's group too, so a group is decided with all it depends on."""
    parent: dict[str, str] = {}

    def find(k: str) -> str:
        while parent.setdefault(k, k) != k:
            k = parent[k]
        return k

    def union(a: str, b: str) -> None:
        parent[find(a)] = find(b)

    members = [(_people_key(r), r) for r in hit_users + hit_persons]
    for r in hit_users:
        for sharer in sharers.get(_email(r), ()):
            s = {**sharer, "collection": _USERS}
            members.append((_people_key(s), s))
            union(_people_key(s), _people_key(r))
    out: dict[str, _Group] = {}
    for k, r in members:
        group = out.setdefault(find(k), _Group())
        if (r["collection"], str(r["id"])) not in group.keys:
            group.keys.add((r["collection"], str(r["id"])))
            group.nodes.append(r)
    return list(out.values())


def _people_key(r: dict[str, Any]) -> str:
    """``_people``'s grouping key."""
    email = (r.get("email") or "").strip().casefold()
    return email or f"{r.get('collection')}:{r['id']}"


def _key(entry: dict[str, Any]) -> tuple[bool, str, str]:
    return (not entry["isCurrentUser"], entry["name"].casefold(), entry["id"])


async def _readable(
    graph: IGraphDBProvider, context: EntityAccessContext, nodes: list[dict[str, Any]], edge_types: list[str],
    deadline: float,
) -> list[dict[str, Any]]:
    """The ``nodes`` linked by ``edge_types`` to a record the caller can read inside ``context``, each on its own."""
    if not nodes:
        return []
    refs = [_person_ref([(r["collection"], r["id"])], edge_types) for r in nodes]
    try:
        probe = await probe_any_readable(graph, context, refs, deadline_seconds=max(0.0, deadline - time.monotonic()))
    except EntityAccessError as exc:
        raise PermissionVerificationUnavailableError() from exc
    if not probe.complete:
        raise PeopleLookupUndecided()
    return [r for r, ref in zip(nodes, refs, strict=True) if (PERSON_ENTITY_TYPE, ref["id"]) in probe.found]


async def _within_deadline(read: Any, deadline: float) -> Any:  # noqa: ANN401
    """``read`` awaited under ``deadline``: past it the lookup is undecided; any other failure is an outage, never
    "no one"."""
    if time.monotonic() >= deadline:
        read.close()
        raise PeopleLookupUndecided()
    try:
        return await asyncio.wait_for(read, timeout=max(0.0, deadline - time.monotonic()))
    except TimeoutError as exc:
        raise PeopleLookupUndecided() from exc
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc


async def _directory_page(
    graph: IGraphDBProvider, org_id: str, fragment: str, after: tuple[str, str] | None, deadline: float,
) -> tuple[list[dict[str, Any]], tuple[str, str] | None]:
    """One page of the nodes ``find_named_nodes`` matches after ``after``, and the keyset of the next page (None after
    the last)."""
    page = await _within_deadline(graph.find_named_nodes(org_id, fragment, limit=DIRECTORY_PAGE, after=after), deadline)
    nxt = (page[-1].get("collection"), str(page[-1].get("id"))) if len(page) >= DIRECTORY_PAGE else None
    return [r for r in page if r.get("id") and r.get("collection") in (_USERS, _PEOPLE)], nxt


async def _users_by_emails(
    graph: IGraphDBProvider, org_id: str, emails: list[str], after: tuple[str, str] | None, deadline: float,
) -> tuple[list[dict[str, Any]], tuple[str, str] | None]:
    """One page of the members holding one of ``emails`` after the keyset ``after``, and the next page's (None after the
    last). The store's page holds members and outsiders alike; only the members are returned."""
    page = await _within_deadline(
        graph.find_nodes_by_emails(org_id, emails, limit=EMAIL_PAGE, after=after), deadline,
    )
    nxt = (page[-1].get("collection"), str(page[-1].get("id"))) if len(page) >= EMAIL_PAGE else None
    return [r for r in page if r.get("id") and r.get("collection") == _USERS], nxt


def _name_texts(r: dict[str, Any]) -> tuple[str, str]:
    return _words(r.get("fullName")), _words(f"{r.get('firstName') or ''} {r.get('lastName') or ''}")


def _user_exact(r: dict[str, Any], wanted: str) -> bool:
    """``people_filter._named_users``'s exact test (an email query: the same address)."""
    if "@" in wanted:
        return _email(r) == wanted
    return wanted in (_email(r), *_name_texts(r))


def _user_prefix(r: dict[str, Any], wanted: str) -> bool:
    """``people_filter._named_users``'s prefix test (none for an email query)."""
    if "@" in wanted:
        return False
    name = _words(r.get("fullName"))
    return len(wanted) >= 3 and (
        name.startswith(wanted) or any(w.startswith(wanted) for w in name.split(" "))
        or _email(r).split("@")[0].startswith(wanted)
    )


def _person_exact(r: dict[str, Any], wanted: str) -> bool:
    """``people_filter._named_persons``'s exact test (an email query: the same whole address)."""
    if "@" in wanted:
        return is_full_address(wanted) and _email(r) == wanted
    return wanted in _name_texts(r)


def _person_prefix(r: dict[str, Any], wanted: str) -> bool:
    """``people_filter._named_persons``'s prefix test (none for an email query)."""
    if "@" in wanted:
        return False
    name = _words(r.get("fullName"))
    return len(wanted) >= 3 and (name.startswith(wanted) or any(w.startswith(wanted) for w in name.split(" ")))


def _entry(group: list[dict[str, Any]], mine: set[tuple[str, str]]) -> dict[str, Any] | None:
    """How one person is listed, from their linked nodes only; None when nothing can name them."""
    ordered = sorted(group, key=lambda u: (u["collection"] != _USERS, str(u["id"])))
    pick = next((u for u in ordered if (u["collection"], u["id"]) in mine), ordered[0])
    name = next((full for u in ordered if (full := (u.get("fullName") or "").strip())
                 and (u["collection"] == _USERS or not is_address(full))), "")
    if not name and _members(ordered):
        # A member's email is the org's own directory; a non-member is never given one.
        name = next((u["email"] for u in _members(ordered) if u.get("email")), "")
    if not name:
        return None
    return {"id": str(pick["id"]), "name": name, "isCurrentUser": (pick["collection"], pick["id"]) in mine}


async def add_org_members(
    graph_provider: IGraphDBProvider,
    org_id: str,
    listed: list[dict[str, Any]],
    *,
    q: str,
    limit: int,
    caller_nodes: list[tuple[str, str]],
) -> list[dict[str, Any]]:
    """``listed`` (the caller and the people linked to a readable record), each marked ``linked``, then the org's
    other members by name, marked ``linked`` false, until ``limit``. A member here is a live (``is_live_identity``)
    active user of ``org_id``, never a service account, never someone ``listed`` already names (by id, or by an email
    one of the listed nodes holds). A typed ``q`` keeps the members the people filter's name rules name (exact or
    prefix). ``linked`` false says only that ``listed`` does not name them: with a typed ``q`` none of the people found
    on readable records in scope is this member (by id or email), with an empty ``q`` none of the recent records ``lookup_recent_people``
    read does. A filter on them can still match a record linked to another node with their email. Only members
    are added: a non-member is listed only through a readable record.

    shortcut: reads every active member of the org per lookup, under ``DEADLINE_SECONDS``; move to a paged, searched
    member read (one that raises on failure) past ~10k members.

    Raises:
        PermissionVerificationUnavailableError: a member or node read failed or ran out of time. Never "no members".
    """
    cap = max(1, min(limit, MAX_LIMIT))
    listed = [{**p, "linked": True} for p in listed]
    if len(listed) >= cap:
        return listed[:cap]
    deadline = time.monotonic() + DEADLINE_SECONDS
    try:
        # Not active=True: the stores read that as isActive == true, and a member written before the field existed
        # has none. is_live_identity below drops the removed and disabled ones.
        docs = await _within_deadline(graph_provider.get_users(org_id, active=False, raise_on_error=True), deadline)
        members = [
            {"id": str(d.get("_key") or d.get("id") or ""), "collection": _USERS, "fullName": d.get("fullName"),
             "firstName": d.get("firstName"), "lastName": d.get("lastName"), "email": d.get("email")}
            for d in docs or []
            # The read follows the org's membership edges; a document naming another org is dropped all the same. A
            # blank orgId (left by a backfill) is the org's, as the stores read it.
            if (d.get("orgId") or org_id) == org_id and not is_a_service_account(d) and is_live_identity(d)
        ]
        member_ids = {m["id"] for m in members}
        # The emails of the listed people that are not members (a person node can share a member's email), so the
        # member behind them is not listed twice.
        others = sorted({str(p["id"]) for p in listed} - member_ids)
        # The read returns each asked node's email-mates too, sorted by id and cut at the limit: a full page may
        # have dropped an asked node, so it is a failed read, not a complete one.
        nodes = await _within_deadline(
            graph_provider.get_person_nodes(org_id, others, limit=RECENT_NODE_READ), deadline) if others else []
        if len(nodes) >= RECENT_NODE_READ:
            raise PermissionVerificationUnavailableError()
    except PermissionVerificationUnavailableError:
        raise
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc
    mine = set(caller_nodes)
    wanted = " ".join(q.split()).lower()
    taken_ids = {str(p["id"]) for p in listed}
    # Read before the name narrows the members: a listed member's other account need not match the name.
    taken_emails = ({_email(m) for m in members if m["id"] in taken_ids}
                    | {_email(n) for n in nodes if str(n.get("id")) in taken_ids}) - {""}
    members = [m for m in members if m["id"] and (not wanted or _user_exact(m, wanted) or _user_prefix(m, wanted))]
    by_person: dict[str, dict[str, Any]] = {}
    for m in sorted(members, key=lambda m: ((_USERS, m["id"]) not in mine, m["id"])):
        if m["id"] in taken_ids or (_email(m) and _email(m) in taken_emails):
            continue
        by_person.setdefault(_email(m) or f"{_USERS}:{m['id']}", m)
    extra = []
    for m in by_person.values():
        name = (m.get("fullName") or "").strip() or " ".join(
            p for p in ((m.get("firstName") or "").strip(), (m.get("lastName") or "").strip()) if p
        ) or (m.get("email") or "").strip()
        if name:
            extra.append({"id": m["id"], "name": name, "isCurrentUser": (_USERS, m["id"]) in mine, "linked": False})
    extra.sort(key=_key)
    return [*listed, *extra][:cap]


__all__ = [
    "DEADLINE_SECONDS", "MAX_LIMIT", "MIN_QUERY_CHARS", "PeopleLookupUndecided", "RECENT_RECORD_SCAN",
    "add_org_members", "lookup_readable_people", "lookup_recent_people", "narrowed",
]
