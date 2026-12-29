"""Whom a name in a record question means (``docs/record-query.md``, "A person by name").

People are asked for the way people talk: by a part of a name, by its words in another order, by what stands in an address.
Whom the name means, who is only near and in what order they come is the answer of the same world without the records the
user cannot read. So how close the name comes is compared among the people shown alone; the people it could mean are asked
about, the closest first, until that is decided, however many of them the user cannot be shown; and a person counts from their
first readable record, indexed or not, as the count itself does. Only time ends the search early, and that is said
(``PeopleUndecided``): never "no one", and never a part of them as if it were all.

``find_records_by_person`` takes a name as a whole and pages by the newest record: its lookup is ``people.match_people``.
"""
from __future__ import annotations

import asyncio
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NamedTuple

from app.agents.actions.knowledge_graph.ops import people as people_op
from app.config.constants.arangodb import CollectionNames
from app.modules.retrieval.entity_permissions import readable_people
from app.modules.retrieval.person_identity import Viewer
from app.utils import clock
from app.utils.concurrency import gather_or_cancel

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.modules.agents.qna.chat_state import ChatState
    from app.modules.retrieval.entity_permissions import EntityAccessContext

    Node = dict[str, Any]

_USERS, _PEOPLE = CollectionNames.USERS.value, CollectionNames.PEOPLE.value

# What finding the people of one question may take of its time: reading the directory and asking who may be shown.
NAMES_SECONDS = 8.0
# So many people of one name are a list to choose from: no more are looked for.
ENOUGH = 20
# How many of those the name only comes close to are told, and what looking for them may add: they are a help.
NEAR_TOLD, _NEAR_SECONDS = 5, 1.0
_DIRECTORY_PAGE = 1000
# So many are asked about first and, when they did not decide it, at a time: many people of one name of whom the user may be told
# of few. They are asked about in so many probes side by side, each of at least so many people: a probe reads so many records a
# round, however many people it is for. One question is not to hold all connections of the store.
_ASKED_FIRST, _ASKED_AT_ONCE = 100, 400
_SIDE_BY_SIDE, _PROBED_AT_LEAST = 4, 25
# The accounts one address has are a handful; an address on more than so many for each person asked about is no person's.
_ACCOUNTS_EACH = 20
# More than can hold one address, or one name of two letters.
_WHOLE_MATCHES = 10_000
# A word of a name shorter than this is matched whole, never as the start of a longer one, and is no word to search by.
_MIN_WORD = 3
# How close a name comes to someone: it is theirs as a whole, its words are, theirs or a word of theirs starts with it, or
# their address holds its words written together. The last names nobody: "danabell@" is Dana Bell's as much as Dan Abell's.
_WHOLE, _SAME_WORDS, _STARTS, _TOGETHER = range(4)


class PeopleUndecided(Exception):
    """The time was over before it was known whom a name means."""


@dataclass(frozen=True)
class Match:
    """One person a name matches, by their nodes. ``near``: the name comes close to them without naming them, so they are
    told, never taken."""

    group: list[Node]
    near: bool = False


class _Place(NamedTuple):
    """Where somebody stands among those a name matches: the closest first, then by name."""

    how: int
    name: str
    node: tuple[str, str]


@dataclass(frozen=True)
class _Somebody:
    """The nodes of one address, and the place of each the name comes close to."""

    nodes: list[Node]
    places: dict[tuple[str, str], _Place]

    @property
    def first(self) -> _Place:
        """No place these nodes can be shown at comes before it."""
        return min(self.places.values())


async def people_named(
    state: ChatState, graph: Any, context: EntityAccessContext, asked: str, *, edge_types: list[str], until: float,  # noqa: ANN401
) -> list[Match]:
    """The people ``asked`` means who are linked by one of ``edge_types`` to a record the user can read: ``me``, an address,
    or a name or a part of one. Those it comes closest to are named, however it comes close; up to ``NEAR_TOLD`` others are
    ``near``. More than ``ENOUGH`` named ones are not all of them, and how many they are depends on where the search stopped:
    only the first ``ENOUGH`` may be told of, and that there are more. ``until``: when the search has to be over
    (``clock.monotonic``).

    Raises:
        PeopleUndecided: it was not known whom the name means by then.
    """
    if asked.casefold() in people_op.SELF_NAMES:
        return [Match(await people_op._caller(state, graph, context))]
    try:
        candidates = await _candidates(graph, context.org_id, asked, until)
        shown = await _shown(graph, context, candidates, edge_types, until)
    except TimeoutError as exc:
        raise PeopleUndecided(asked) from exc
    named = _named(shown)
    return [*(Match(nodes) for _, nodes in shown[:named]),
            *(Match(nodes, near=True) for _, nodes in shown[named:named + NEAR_TOLD])]


# ---- who the name comes close to ------------------------------------------------------------------------------------------


async def _candidates(graph: Any, org_id: str, asked: str, until: float) -> list[_Somebody]:  # noqa: ANN401
    """Everybody of the directory ``asked`` comes close to, by the first place they can be shown at."""
    emails = Viewer.of_install().shows_member_email
    if "@" in asked or len(_as_stored(asked)) < _MIN_WORD:
        # An address, and a name of one or two letters, is only ever matched whole. A member's address is a match only while
        # the install shows addresses; one typed for a non-member stays one.
        async with asyncio.timeout(_left(until)):
            members, outsiders = await gather_or_cancel(
                graph.find_users(org_id, asked, limit=_WHOLE_MATCHES, match_email=emails),
                graph.find_people(org_id, asked, limit=_WHOLE_MATCHES))
        if max(len(members), len(outsiders)) >= _WHOLE_MATCHES:
            raise TimeoutError  # there are more, and whoever may be shown can be one of those
        found = [(_WHOLE, n) for n in (*({**u, "collection": _USERS} for u in members), *({**p, "collection": _PEOPLE} for p in outsiders))]
    else:
        found = [(how, n) for n in await _directory(graph, org_id, asked, until)
                 if (how := _closeness(asked, n, emails=emails)) is not None]
    places = {_key(n): _Place(how, _as_stored(n.get("fullName")), _key(n)) for how, n in found}
    people = [_Somebody(group, {_key(n): places[_key(n)] for n in group}) for group in people_op._people([n for _, n in found])]
    return sorted(people, key=lambda somebody: somebody.first)


async def _directory(graph: Any, org_id: str, asked: str, until: float) -> list[Node]:  # noqa: ANN401
    """The nodes with a word of ``asked`` in their name or address. Whoever it comes close to has every word of it, so any one
    of them finds all of them: the longest, or, where that one is everywhere (the company's name stands in every address), one
    that fits a page."""
    words = "".join(c if c.isalnum() else " " for c in asked.lower()).split()  # as the stores compare, not case folded
    # The short words of a name are parts of half the directory: read by only when it has no other.
    fragments = sorted({w for w in words if len(w) >= _MIN_WORD} or set(words), key=lambda w: (-len(w), w)) or [_as_stored(asked)]
    nodes: list[Node] = []
    async with asyncio.timeout(_left(until)):
        for fragment in fragments:
            page = await graph.find_named_nodes(org_id, fragment, limit=_DIRECTORY_PAGE)
            if len(page) < _DIRECTORY_PAGE:
                return list(page)
            nodes = nodes or list(page)
        page = nodes
        while len(page) >= _DIRECTORY_PAGE:
            _left(until)
            page = await graph.find_named_nodes(org_id, fragments[0], limit=_DIRECTORY_PAGE, after=_key(page[-1]))
            nodes = [*nodes, *page]
    return nodes


def _closeness(asked: str, node: Mapping[str, Any], *, emails: bool) -> int | None:
    """How close ``asked`` comes to the person of ``node``, None when it does not. A member's words are those of their name and,
    while the install shows emails, of their address; a non-member's those of their name alone. With emails hidden a name
    that holds an address, as connectors store for a person without one, is none."""
    full, first, last = (str(node.get(k) or "") for k in ("fullName", "firstName", "lastName"))
    names = [n for n in (full, first, last, f"{first} {last}") if n.strip() and (emails or "@" not in n)]
    member = node.get("collection") != _PEOPLE
    before_at = str(node.get("email") or "").partition("@")[0] if member and emails else ""
    text, words, address = _as_stored(asked), _words(asked), _words(before_at)
    if text in (_as_stored(n) for n in names if n in (full, f"{first} {last}")):
        return _WHOLE
    held = {*address, *(w for n in names for w in _words(n))}
    if words and all(w in held for w in words):
        return _SAME_WORDS
    if words and all(w in held or (len(w) >= _MIN_WORD and any(h.startswith(w) for h in held)) for w in words) or any(
            _as_stored(n).startswith(text) for n in (*names, before_at)):
        return _STARTS
    together = "".join(words)
    return _TOGETHER if len(words) > 1 and any(a.startswith(together) for a in address) else None


def _words(text: object) -> list[str]:
    """The words of a name or of the part of an address before the @: runs of letters and digits, case folded."""
    folded = unicodedata.normalize("NFC", str(text or "")).casefold()
    return "".join(c if c.isalnum() else " " for c in folded).split()


def _as_stored(text: object) -> str:
    """A name as the stores compare one: lower case, which is not the case folding of every letter, spaces collapsed."""
    return " ".join(str(text or "").lower().split())


def _key(node: Mapping[str, Any]) -> tuple[str, str]:
    return str(node["collection"]), str(node["id"])


# ---- who of them may be shown ----------------------------------------------------------------------------------------------


async def _shown(
    graph: Any, context: EntityAccessContext, candidates: list[_Somebody], edge_types: list[str], until: float,  # noqa: ANN401
) -> list[tuple[_Place, list[Node]]]:
    """Those of ``candidates`` the user may be shown, in their order: all of them, or as many as decide the answer."""
    shown: list[tuple[_Place, list[Node]]] = []
    settled = False
    done = 0
    while done < len(candidates):
        following = candidates[done].first
        if _settled(shown, following, near=NEAR_TOLD):
            break
        if not settled and _settled(shown, following, near=0):
            # Whom the name means is known. Who only comes close is told as a help and does not hold the answer up.
            settled, until = True, min(until, clock.monotonic() + _NEAR_SECONDS)
        asked = candidates[done:done + (_ASKED_AT_ONCE if done else _ASKED_FIRST)]
        try:
            shown += await _readable(graph, context, asked, edge_types, until)
        except TimeoutError:
            if not settled:
                raise
            break
        done += len(asked)
        shown.sort(key=lambda one: one[0])
    return shown


def _named(shown: list[tuple[_Place, list[Node]]]) -> int:
    """How many of ``shown``, from the first on, the name means: all it comes closest to. Written together it names nobody."""
    best = shown[0][0].how if shown else _TOGETHER
    return 0 if best == _TOGETHER else sum(place.how == best for place, _ in shown)


def _settled(shown: list[tuple[_Place, list[Node]]], following: _Place, *, near: int) -> bool:
    """Whether nobody whose place is ``following`` or after it can change whom the name means, or who are the first ``near``
    of the others."""
    certain = [one for one in shown if one[0] < following]
    if not certain:
        return False
    named, best = _named(certain), certain[0][0].how
    if named > ENOUGH:
        return True
    return not (named and following.how == best) and len(certain) - named >= near


async def _readable(
    graph: Any, context: EntityAccessContext, asked_about: list[_Somebody], edge_types: list[str], until: float,  # noqa: ANN401
) -> list[tuple[_Place, list[Node]]]:
    """Those of ``asked_about`` with a record the user can read, by the nodes they may be shown by."""
    found = {_key(n): n for somebody in asked_about for n in somebody.nodes}
    # A record may name the person by another account of the same address, whatever that one is called.
    async with asyncio.timeout(_left(until)):
        accounts = await graph.get_person_nodes(context.org_id, [i for _, i in found], limit=len(found) * _ACCOUNTS_EACH)
    for n in accounts:
        found.setdefault(_key(n), {"id": n["id"], "collection": n["collection"], "fullName": n.get("name"), "email": n.get("email")})
    groups = people_op._people(list(found.values()))
    # The accounts of a member are one person in the directory. Whoever is outside it is known from records alone, so each is
    # asked about apart: what a record the user cannot read calls somebody is not told, and speaks for nobody.
    parts = [[part for part in (people_op._members(g), *([n] for n in g if n not in people_op._members(g))) if part] for g in groups]
    nodes_of = [people_op._nodes(part) for group in parts for part in group]
    size, left = max(_PROBED_AT_LEAST, -(-len(nodes_of) // _SIDE_BY_SIDE)), _left(until)
    probes = await gather_or_cancel(*(readable_people(graph, context, nodes_of[i:i + size], edge_types=edge_types, deadline_seconds=left)
                                      for i in range(0, len(nodes_of), size)))
    if not all(decided for _, decided in probes):
        raise TimeoutError
    places = {k: place for somebody in asked_about for k, place in somebody.places.items()}
    each, out = iter([seen for readable, _ in probes for seen in readable]), []
    for group in parts:
        nodes = [n for part, seen in [(part, next(each)) for part in group] if seen for n in part]
        if places_shown := [places[_key(n)] for n in nodes if _key(n) in places]:
            out.append((min(places_shown), nodes))
    return out


def _left(until: float) -> float:
    """The seconds left before ``until``; TimeoutError when there are none."""
    left = until - clock.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


__all__ = ["NAMES_SECONDS", "Match", "PeopleUndecided", "people_named"]
