"""The people the caller may pick in a people filter before any question is asked (``GET /search/people``), for the
chat composer and for the Knowledge listing's Author filter.

The read never enumerates what the caller can read: the directory is read by the name's text (``find_named_nodes``,
the same match ``find_people_linked_to_records`` makes, paged), then each node the name rules could name is probed
for one record the caller can read that links it by one of the asked roles (``entity_permissions.probe_any_readable``:
any such record decides, so a person with many records costs one window of them, not a walk of all).
The name rules of the people filter (``people_filter._named_users`` and ``_named_persons``: an exact name or email
before a prefix, from 3 characters, every user of a matched email) are applied only to the nodes the probe found
readable (the users sharing a listed person's email are read after that check, ``EMAILS_PER_READ`` addresses a
read), and the cut to ``limit`` comes last, so who is listed, and in what order, is the answer of the same world
with every record the caller cannot read deleted. No cap is counted before the access check. The whole lookup runs
under one deadline (``DEADLINE_SECONDS``); when the deadline, or a store's scan cap, leaves any node undecided the
lookup fails with the generic "try again" error, never a part of the list.
"""
from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.ops.people import _members, _people
from app.config.constants.arangodb import CollectionNames
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.entity_permissions import (
    PERSON_ENTITY_TYPE,
    EntityAccessContext,
    EntityAccessError,
    _person_ref,
    probe_any_readable,
)
from app.modules.retrieval.people_filter import (
    _email,
    _named_persons,
    _named_users,
    _words,
)
from app.modules.retrieval.person_roles import edge_types_for
from app.services.graph_db.common.utils import EMAIL_NODES_MAX, is_full_address

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

MIN_QUERY_CHARS = 2
MAX_LIMIT = 20
# One deadline for the whole lookup: the directory pages, the email reads and the probe. Past it the lookup fails.
DEADLINE_SECONDS = 3.0
DIRECTORY_PAGE = 1000
# Memory guard on the directory read; past it the lookup fails as at the deadline, never with a part of the list.
MAX_DIRECTORY_NODES = 50_000
# Addresses asked of the store in one read when the people listed widen to every user of their email.
EMAILS_PER_READ = 200

_USERS = CollectionNames.USERS.value
_PEOPLE = CollectionNames.PEOPLE.value


class PeopleLookupUndecided(PermissionVerificationUnavailableError):
    """The lookup could not decide every node the name may name (deadline, a store's scan cap or the memory guard).
    Answered as the generic "try again" error, never as no one or as a part of the list."""


def narrowed(context: EntityAccessContext, connector_ids: Iterable[str] | None) -> EntityAccessContext:
    """``context`` kept to ``connector_ids`` (apps or collections) when given: a narrowing only, an id the caller does
    not reach adds nothing."""
    if connector_ids is None:
        return context
    from dataclasses import replace

    keep = frozenset(c for c in connector_ids if c)
    return replace(
        context,
        app_level_app_ids=context.app_level_app_ids & keep,
        record_level_app_ids=context.record_level_app_ids & keep,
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
    every node it reads raises rather than answer in part.

    ``caller_nodes`` are the caller's own ``(collection, id)`` nodes, which mark ``isCurrentUser``.

    Raises:
        ValueError: the context has no org (before any read).
        PermissionVerificationUnavailableError: a graph read or the access check failed. Never read as "no one".
        PeopleLookupUndecided: the deadline or a scan cap left a node undecided.
    """
    if not context.org_id:
        raise ValueError("A people lookup needs an org")
    asked = " ".join((q or "").split())
    if len(asked) < MIN_QUERY_CHARS or not context.app_ids:
        return []
    deadline = time.monotonic() + DEADLINE_SECONDS
    nodes = await _readable_named(graph_provider, context, asked.lower(), edge_types_for(roles), deadline)
    mine = set(caller_nodes)
    shown = [entry for group in _people(nodes) if (entry := _entry(group, mine)) is not None]
    # The cut comes after the access check, so a readable person is never dropped for people the caller cannot see.
    shown.sort(key=lambda p: (not p["isCurrentUser"], p["name"].casefold(), p["id"]))
    return shown[: max(1, min(limit, MAX_LIMIT))]


async def _readable_named(
    graph: IGraphDBProvider, context: EntityAccessContext, wanted: str, edge_types: list[str], deadline: float,
) -> list[dict[str, Any]]:
    """The nodes ``wanted`` names among those linked to a readable record: the people filter's answer for the same
    name, read from the name's side instead of the readable records' side."""
    fragment = wanted if "@" in wanted else wanted.split(" ")[0]
    rows = await _directory(graph, context.org_id, fragment, deadline)
    users = [r for r in rows if r["collection"] == _USERS]
    persons = [r for r in rows if r["collection"] == _PEOPLE]
    # Every node any reading of the rules could name: exact and prefix hits alike, so an exact hit the caller cannot
    # read never hides a prefix hit they can.
    candidates = [r for r in users if _could_name_user(r, wanted)]
    candidates += [r for r in persons if _could_name_person(r, wanted)]
    readable = await _readable(graph, context, candidates, edge_types, deadline)
    readable_users = [r for r in readable if r["collection"] == _USERS]
    named = _named_users(readable_users, wanted)
    # Every readable user of a named email, also one whose name and email lack the fragment: read after the access
    # check, so only for people already shown (one more read each, as before).
    emails = {_email(r) for r in named} - {""}
    others = sorted(e for e in emails if fragment not in e)
    probed = {r["id"] for r in candidates if r["collection"] == _USERS}
    # A user the fragment matched but no name rule names still joins a named email's group, as before.
    sharers = [r for r in users if r["id"] not in probed and _email(r) in emails]
    seen = {r["id"] for r in users}
    for start in range(0, len(others), EMAILS_PER_READ):
        for r in await _by_emails(graph, context.org_id, others[start:start + EMAILS_PER_READ], deadline):
            if r["collection"] == _USERS and _email(r) in emails and r["id"] not in seen:
                seen.add(r["id"])
                sharers.append(r)
    if sharers:
        readable_users += await _readable(graph, context, sharers, edge_types, deadline)
    readable_users.sort(key=lambda r: str(r["id"]))
    readable_persons = sorted((r for r in readable if r["collection"] == _PEOPLE), key=lambda r: str(r["id"]))
    hits = _named_users(readable_users, wanted) + _named_persons(readable_persons, wanted)
    return [
        {"id": str(r["id"]), "collection": r["collection"], "fullName": r.get("fullName"), "email": r.get("email")}
        for r in hits
    ]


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


async def _directory(graph: IGraphDBProvider, org_id: str, fragment: str, deadline: float) -> list[dict[str, Any]]:
    """Every node ``find_named_nodes`` matches, page by page under ``deadline``."""
    rows: list[dict[str, Any]] = []
    after: tuple[str, str] | None = None
    while True:
        if time.monotonic() >= deadline or len(rows) > MAX_DIRECTORY_NODES:
            raise PeopleLookupUndecided()
        try:
            page = await asyncio.wait_for(
                graph.find_named_nodes(org_id, fragment, limit=DIRECTORY_PAGE, after=after),
                timeout=max(0.0, deadline - time.monotonic()),
            )
        except TimeoutError as exc:
            raise PeopleLookupUndecided() from exc
        except Exception as exc:
            raise PermissionVerificationUnavailableError() from exc
        page = [r for r in page if r.get("id") and r.get("collection") in (_USERS, _PEOPLE)]
        rows += page
        if len(page) < DIRECTORY_PAGE:
            return rows
        after = (page[-1]["collection"], str(page[-1]["id"]))


async def _by_emails(graph: IGraphDBProvider, org_id: str, emails: list[str], deadline: float) -> list[dict[str, Any]]:
    """The nodes holding one of ``emails``, in one read under ``deadline``. A read that hit its row bound cannot be
    taken as all of them, so it leaves the lookup undecided."""
    if time.monotonic() >= deadline:
        raise PeopleLookupUndecided()
    try:
        rows = await asyncio.wait_for(
            graph.find_nodes_by_emails(org_id, emails), timeout=max(0.0, deadline - time.monotonic()),
        )
    except TimeoutError as exc:
        raise PeopleLookupUndecided() from exc
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc
    if len(rows) >= EMAIL_NODES_MAX:
        raise PeopleLookupUndecided()
    return [r for r in rows if r.get("id") and r.get("collection") in (_USERS, _PEOPLE)]


def _name_texts(r: dict[str, Any]) -> tuple[str, str]:
    return _words(r.get("fullName")), _words(f"{r.get('firstName') or ''} {r.get('lastName') or ''}")


def _could_name_user(r: dict[str, Any], wanted: str) -> bool:
    """``people_filter._named_users``'s exact test or its prefix test, either one."""
    if "@" in wanted:
        return _email(r) == wanted
    name, parts = _name_texts(r)
    if wanted in (_email(r), name, parts):
        return True
    return len(wanted) >= 3 and (
        name.startswith(wanted) or any(w.startswith(wanted) for w in name.split(" "))
        or _email(r).split("@")[0].startswith(wanted)
    )


def _could_name_person(r: dict[str, Any], wanted: str) -> bool:
    """``people_filter._named_persons``'s exact test or its prefix test, either one."""
    if "@" in wanted:
        return is_full_address(wanted) and _email(r) == wanted
    name, parts = _name_texts(r)
    if wanted in (name, parts):
        return True
    return len(wanted) >= 3 and (name.startswith(wanted) or any(w.startswith(wanted) for w in name.split(" ")))


def _entry(group: list[dict[str, Any]], mine: set[tuple[str, str]]) -> dict[str, Any] | None:
    """How one person is listed, from their linked nodes only; None when nothing can name them."""
    ordered = sorted(group, key=lambda u: (u["collection"] != _USERS, str(u["id"])))
    pick = next((u for u in ordered if (u["collection"], u["id"]) in mine), ordered[0])
    name = next((u["fullName"].strip() for u in ordered if (u.get("fullName") or "").strip()), "")
    if not name and _members(ordered):
        # A member's email is the org's own directory; a non-member is never given one.
        name = next((u["email"] for u in _members(ordered) if u.get("email")), "")
    if not name:
        return None
    return {"id": str(pick["id"]), "name": name, "isCurrentUser": (pick["collection"], pick["id"]) in mine}


__all__ = [
    "DEADLINE_SECONDS", "MAX_DIRECTORY_NODES", "MAX_LIMIT", "MIN_QUERY_CHARS", "PeopleLookupUndecided",
    "lookup_readable_people", "narrowed",
]
