"""What the keys of a dashboard name, for one person: a name, or that they may not see one.

A key that names something hidden from the viewer and a key that names nothing go the same way through the same reads
and come out as the same words. Every question ends by the caller's deadline; one about a person that is still open then
reads as "not shown".
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import spawn_in_request
from app.modules.dashboards.contract import QueryKey
from app.modules.dashboards.words import A_PERSON, Word, Words, named
from app.modules.retrieval.entity_permissions import (
    PERSON_ENTITY_TYPE,
    _person_ref,
    admit,
    admitted_node_ids,
    probe_any_readable,
)
from app.modules.retrieval.person_identity import (
    MAX_PERSON_NODES,
    group_people,
    name_of,
    people_of,
)
from app.modules.retrieval.person_identity import Viewer as NameReader
from app.modules.retrieval.record_fields import PERSON_EDGES
from app.modules.retrieval.record_query.pushdown import Pushdown
from app.utils import clock
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.modules.dashboards.viewer import Viewer
    from app.modules.retrieval.entity_permissions import (
        EntityAccessContext,
        ReadableProbe,
    )

logger = logging.getLogger(__name__)

# Kept back from the deadline, so that the answer is put together before it.
_MARGIN_SECONDS: Final = 0.25
# People asked for in one read, so that all nodes of each are inside what it gives (MAX_PERSON_NODES).
_PEOPLE_AT_ONCE: Final = 20
# How many of these reads one answer has open together.
_NAMED_AT_A_TIME: Final = 4


class NamesUnread(Exception):
    """What the viewer may see could not be read: not the same as nothing to see."""


@dataclass(frozen=True)
class Names:
    """The name of each key as this viewer sees it, None where they may not, and the ids of the viewer's own accounts. Empty for a
    person they are shown who has no name that may be: one without any, or somebody outside the organisation whose source sends
    their address as their name."""

    of: Mapping[QueryKey, str | None]
    mine: frozenset[str]

    def words(self, sentence: Iterable[Word]) -> Words:
        """``sentence`` with names in place of keys. A person who is not shown, or has no name to show, is "a person", anything
        else "something you can't open"."""
        shown = (A_PERSON if w.kind == "person" and not self.of.get(QueryKey(w.kind, w.text)) else w for w in sentence)
        return named(shown, self.of.get)


async def describe(viewer: Viewer, keys: Iterable[QueryKey], deadline: float) -> Names:
    """The names of ``keys``, by ``deadline`` (``clock.monotonic``). Raises NamesUnread when a container, a record, the
    viewer's own accounts or the people could not be read."""
    asked = list(dict.fromkeys(keys))
    return await with_people(viewer, await places(viewer, asked, deadline), deadline, or_say_so=True)


async def places(viewer: Viewer, keys: Iterable[QueryKey], deadline: float) -> Names:
    """The names of the containers and records among ``keys`` and the viewer's own accounts, with nobody named yet: what
    decides which of the keys may take part in a question. Raises NamesUnread."""
    asked = list(dict.fromkeys(keys))
    ids = {kind: [k.id for k in asked if k.kind == kind] for kind in ("container", "parent", "person")}
    context, until = viewer.context, deadline - _MARGIN_SECONDS
    if context is None:
        raise NamesUnread
    reads = [spawn_in_request(read) for read in (
        _containers(viewer, context, ids["container"]), _parents(viewer, context, ids["parent"], until),
        _own_accounts(viewer, context, bool(ids["person"])))]
    try:
        async with asyncio.timeout(max(0.0, until - clock.monotonic())):
            containers, parents, mine = await asyncio.gather(*reads)
    except Exception as exc:
        log_failure(logger, "dashboards.names_unread", exc, include_error_text=False)
        raise NamesUnread from exc
    finally:
        for read in reads:  # when one failed the others are of no use; nobody waits for them to stop
            read.cancel()
    found = {"container": containers, "parent": parents, "person": {}}
    return Names({k: found[k.kind].get(k.id) for k in asked}, mine)


async def with_people(viewer: Viewer, seen: Names, deadline: float, *, or_say_so: bool = False) -> Names:
    """``seen`` with the people among its keys named; somebody who cannot be named in time is not shown. ``or_say_so``: raises
    NamesUnread when the search for them failed; without it nothing fails, for a tile has its number without a name."""
    may_name = viewer.policy is not None and viewer.policy.people_and_companies and viewer.context is not None
    ids = [k.id for k in seen.of if k.kind == "person"] if may_name else []
    people = await _people(viewer, viewer.context, ids, seen.mine, deadline - _MARGIN_SECONDS, or_say_so=or_say_so) if ids else {}
    return Names({k: people.get(k.id) if k.kind == "person" else name for k, name in seen.of.items()}, seen.mine)


async def _containers(viewer: Viewer, context: EntityAccessContext, ids: list[str]) -> dict[str, str]:
    # A collection, or any other source as a whole, is an app: which of them they can open is known already.
    apps = {i: context.app_names.get(i, "") for i in ids if i in context.app_ids}
    ids = [i for i in ids if i not in apps]
    if not ids:
        return apps
    # The check, and not the containers listed in the context: those of an app that opens as a whole are not listed there.
    shown = await admitted_node_ids(viewer.graph, context, ids)
    # Asked also when none is shown: a hidden one, a missing one and a shown one cost the same.
    docs = await viewer.graph.get_nodes_by_field_in(
        CollectionNames.RECORD_GROUPS.value, "id", sorted(shown), return_fields=["id", "groupName", "connectorId"],
        raise_on_error=True)
    return apps | {str(d["id"]): str(d.get("groupName") or "") for d in docs if str(d.get("connectorId") or "") in context.app_ids}


async def _parents(viewer: Viewer, context: EntityAccessContext, ids: list[str], until: float) -> dict[str, str]:
    if not ids:
        return {}
    proof = await admit(viewer.graph, context, ids)
    rows = await viewer.graph.get_record_query_rows(
        context.org_id, admitted=proof, pushdown=Pushdown(), timeout_seconds=max(0.0, until - clock.monotonic()))
    # The check knows what a person may open, not which apps this answer leaves out.
    return {str(r["_key"]): str(r.get("recordName") or "") for r in rows if str(r.get("connectorId") or "") in context.app_ids}


async def _own_accounts(viewer: Viewer, context: EntityAccessContext, asked: bool) -> frozenset[str]:  # noqa: FBT001
    people = await people_of(viewer.graph, context.org_id, [context.user_key]) if asked else []
    return frozenset({context.user_key, *(i for person in people for i in person.ids)})


async def _people(
    viewer: Viewer, context: EntityAccessContext, ids: list[str], mine: frozenset[str], until: float, *, or_say_so: bool,
) -> dict[str, str | None]:
    """Named by the rule of the people lookup: a person is shown when one of their accounts holds a role on a record the
    viewer can open. Not known in time reads as not shown.

    A failure is told only where it says nothing of whom the key names. Looking for the accounts of a key is the same read
    whoever they are of. The records those stand on are read for somebody who exists, and for nobody else: so the viewer's
    own account is looked for beside them, and an outage shows there. A failure of the other look alone reads as not shown."""
    same_for_all: list[asyncio.Task[Any]] = []
    if or_say_so and context.user_key:  # who may open nothing has none, and nobody is looked for then
        same_for_all.append(spawn_in_request(_probe(viewer, context, [_own_ref(context.user_key)], until)))
    nodes = spawn_in_request(_nodes(viewer, context, ids))
    same_for_all.append(nodes)
    looking = spawn_in_request(_readable_people(viewer, context, nodes, mine, until))
    try:
        done, _ = await asyncio.wait(same_for_all, timeout=max(0.0, until - clock.monotonic()))
        failed = [exc for task in done if (exc := task.exception()) is not None]
        for exc in failed:
            log_failure(logger, "dashboards.people_unread", exc, include_error_text=False)
        if failed:
            if or_say_so:
                raise NamesUnread from failed[0]
            return {}
        done, _ = await asyncio.wait({looking}, timeout=max(0.0, until - clock.monotonic()))
        return looking.result() if done else {}
    finally:
        for task in (looking, *same_for_all):
            task.cancel()  # changes nothing for one that is ready


async def _nodes(viewer: Viewer, context: EntityAccessContext, ids: list[str]) -> list[dict[str, Any]]:
    return [n for n in await viewer.graph.get_person_nodes(context.org_id, ids, limit=MAX_PERSON_NODES) if n.get("id")]


def _refs_of(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [_person_ref([(str(n.get("collection") or ""), str(n["id"]))], PERSON_EDGES) for n in nodes]


def _own_ref(user_key: str) -> dict[str, Any]:
    return _person_ref([(CollectionNames.USERS.value, user_key)], PERSON_EDGES)


async def _probe(viewer: Viewer, context: EntityAccessContext, refs: list[dict[str, Any]], until: float) -> ReadableProbe:
    return await probe_any_readable(viewer.graph, context, refs, deadline_seconds=max(0.0, until - clock.monotonic()))


async def _readable_people(
    viewer: Viewer, context: EntityAccessContext, found: asyncio.Task[list[dict[str, Any]]], mine: frozenset[str], until: float,
) -> dict[str, str | None]:
    try:
        nodes = await found
    except Exception:  # told by whoever began the read
        return {}
    refs = _refs_of(nodes)
    asked = [ref for n, ref in zip(nodes, refs, strict=True) if str(n["id"]) not in mine]
    for last in (False, True):
        try:
            probe = await _probe(viewer, context, asked, until)
            break
        except Exception as exc:
            if last:
                log_failure(logger, "dashboards.person_unread", exc, include_error_text=False)
                return {}
    return _names_of(nodes, refs, mine, probe)


def _names_of(nodes: list[dict[str, Any]], refs: list[dict[str, Any]], mine: frozenset[str], probe: ReadableProbe) -> dict[str, str | None]:
    seen = [n for n, ref in zip(nodes, refs, strict=True)
            if str(n["id"]) in mine or (PERSON_ENTITY_TYPE, ref["id"]) in probe.found]
    reader = NameReader.of_install()
    named_as = {person.key: name_of(person, reader) for person in group_people(seen)}
    return {i: named_as.get(person.key) for person in group_people(nodes) for i in person.ids}


async def _people_seen(
    viewer: Viewer, context: EntityAccessContext, ids: list[str], mine: frozenset[str], until: float,
) -> tuple[dict[str, str | None], bool]:
    """The people of ``ids`` who are somebody, None for one the viewer is not shown, and whether everybody was looked at before
    ``until``: without it a None may only not be known yet. A failed read raises. The viewer's own account is looked for beside
    them, so that there is always something to read: an outage must not tell somebody who is hidden from nobody."""
    nodes = await _nodes(viewer, context, ids)
    refs = _refs_of(nodes)
    own = [_own_ref(context.user_key)] if context.user_key else []
    probe = await _probe(viewer, context, [*own, *(ref for n, ref in zip(nodes, refs, strict=True) if str(n["id"]) not in mine)], until)
    return _names_of(nodes, refs, mine, probe), probe.complete


async def name_people(viewer: Viewer, ids: Iterable[str], deadline: float) -> dict[str, str | None]:
    """The names of the people of ``ids`` by the rule of a live tile, for this viewer now. None for one they are not shown, who
    is the same as nobody; empty for one who has no name to show. An id that is missing from the answer was not looked up: not by
    ``deadline`` (``clock.monotonic``), or not at all, where names are switched off. That is never the same as somebody who is not
    shown."""
    asked = sorted(set(ids))
    context, until = viewer.context, deadline - _MARGIN_SECONDS
    if viewer.unsupported is not None or context is None or viewer.policy is None or not viewer.policy.people_and_companies or not asked:
        return {}
    known: dict[str, str | None] = {}
    turns = asyncio.Semaphore(_NAMED_AT_A_TIME)

    async def some(those: list[str], mine: frozenset[str]) -> None:
        async with turns:
            names, all_looked_at = await _people_seen(viewer, context, those, mine, until)
        known.update({i: names.get(i) for i in those if all_looked_at or names.get(i) is not None})

    async def everybody() -> None:
        mine = await _own_accounts(viewer, context, True)
        ended = await asyncio.gather(
            *(some(asked[at:at + _PEOPLE_AT_ONCE], mine) for at in range(0, len(asked), _PEOPLE_AT_ONCE)), return_exceptions=True)
        for failed in ended:
            if isinstance(failed, BaseException):
                raise failed

    looking = spawn_in_request(everybody())
    try:
        async with asyncio.timeout(max(0.0, until - clock.monotonic())):
            await looking
    except Exception as exc:
        log_failure(logger, "dashboards.people_unread", exc, include_error_text=False)
    finally:
        looking.cancel()
    return known


async def names_person(viewer: Viewer, record_id: str, person_id: str) -> bool:
    """Whether the record ``record_id`` itself holds the person of ``person_id``, by a name the viewer may see; not when they
    can't open it. What only another record says of them, another account's name, does not count. A failed read raises."""
    if viewer.context is None:
        return False
    proof = await admit(viewer.graph, viewer.context, [record_id])
    rows = await viewer.graph.get_record_query_rows(viewer.context.org_id, admitted=proof, pushdown=Pushdown()) if proof.ids else []
    accounts = {i for person in await people_of(viewer.graph, viewer.context.org_id, [person_id]) for i in person.ids}
    held = [p for row in rows for p in row.get("people") or () if str(p.get("id") or "") in accounts]
    reader = NameReader.of_install()
    return any(name_of(person, reader) for person in group_people(held))


async def ids_to_keep(viewer: Viewer, ids: Iterable[str]) -> dict[str, str]:
    """For each of ``ids`` the id of its person that may be stored: a member's own node where they have one, since the erase of a
    member takes that and leaves the node of the outsider they once were. An id of nobody stays. A failed read raises."""
    asked = sorted(set(ids))
    kept = {i: i for i in asked}
    for start in range(0, len(asked), _PEOPLE_AT_ONCE):
        for person in await people_of(viewer.graph, viewer.org_id, asked[start:start + _PEOPLE_AT_ONCE]):
            members = [i for collection, i in person.nodes if collection == CollectionNames.USERS.value]
            kept |= {i: min(members or person.ids) for i in person.ids if i in kept}
    return kept


__all__ = ["Names", "NamesUnread", "describe", "ids_to_keep", "name_people", "names_person", "places", "with_people"]
