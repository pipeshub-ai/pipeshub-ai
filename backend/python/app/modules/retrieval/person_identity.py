"""One person, however many graph nodes name them.

A connector writes one ``users`` node per account and record_people one
``person`` node per outsider, so a human can be several nodes. Nodes sharing
an email (case-insensitive) are one person, as ``find_users`` and
``find_records_by_person`` already treat them; a node without an email is a
person on its own. Every lookup is org-scoped by the provider: an id from
another org, or no node at all, resolves to nothing, never to its owner.

``label_for``, and ``name_of`` by the same rule, are the only places a person becomes text (docs/record-query.md, "Person
labels"). A Person node is a merged identity that does not record which source record supplied its email, so a node-level
email has no access rule a label could check: a member is named with their email only while the install shows emails
(``HIDE_EMAIL``), and a non-member is named, never given an email.
"""

from __future__ import annotations

import html
import logging
import re
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from app.config.constants.arangodb import CollectionNames
from app.utils.hide_email import emails_hidden

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

# Nodes one lookup returns: a handful per email in practice, so this only
# bounds a caller that names hundreds of people.
MAX_PERSON_NODES = 200
# Longer names are cut: a label is one line of a list the model reads.
NAME_MAX_CHARS = 80
NOT_A_MEMBER = "not a member"
UNNAMED = "unnamed"


def person_key(email: str | None, node_id: str, collection: str = "") -> str:
    """What makes two nodes one person: their email, else the node itself
    (with its collection when known: a member and an outsider may share an id)."""
    address = (email or "").strip().casefold()
    if address:
        return address
    return f"id:{collection}:{node_id}" if collection else f"id:{node_id}"


@dataclass(frozen=True)
class Person:
    key: str
    ids: tuple[str, ...]
    name: str
    email: str
    nodes: tuple[tuple[str, str], ...] = ()
    """``(collection, id)`` of each node, sorted; empty when the nodes came without a collection."""

    @property
    def member(self) -> bool:
        """One of the person's nodes is a member (``users``). Nodes that came without a collection are not, so a
        label then gives no email."""
        return any(collection == CollectionNames.USERS.value for collection, _ in self.nodes)

    @property
    def label(self) -> str:
        """``label_for`` as this install shows people."""
        return label_for(self, Viewer.of_install())


@dataclass(frozen=True)
class Viewer:
    """What a label may show its reader: a member's email only while the install shows emails."""

    shows_member_email: bool

    @classmethod
    def of_install(cls) -> Viewer:
        return cls(shows_member_email=not emails_hidden())


# What nobody sees, beside controls, marks and spaces (``_seen``): fillers and a blank pattern that count as letters or symbols.
_BLANK = frozenset("\u115f\u1160\u2800\u3164\uffa0")
_WRITTEN_AT = re.compile(r"[(\[{]\s*at\s*[)\]}]", re.IGNORECASE)
_WRITTEN_DOT = re.compile(r"[(\[{]\s*dot\s*[)\]}]", re.IGNORECASE)
# Before an @ these begin something new, as a handle: "Zoe (@zoe)", "Support @Acme".
_BEGINS = frozenset(" ([{<|/,;:\"'")
_WORDS = re.compile(r"\w+")


def _seen(char: str) -> bool:
    return char == " " or not (unicodedata.category(char)[0] in "CMZ" or char in _BLANK)


def _as_read(text: str) -> str:
    """``text`` with every spelling of an address made one: nothing unseen or combining, look-alikes of a letter, an @ or a dot
    as the plain one, and what is written as code or as "(at)" as what it stands for. To judge by, never to show."""
    plain = html.unescape(unquote(text))
    plain = unicodedata.normalize("NFKC", "".join(filter(_seen, plain))).replace("\u3002", ".")
    return _WRITTEN_DOT.sub(".", _WRITTEN_AT.sub("@", plain)).casefold()


def _words(text: str) -> list[str]:
    return [word for word in _WORDS.findall(text) if word not in ("at", "dot")]


def _spells(name: str, email: str) -> bool:
    """Whether ``name`` holds ``email``, both as read: as it stands but for spaces, or its words in their order, as in
    "zoe at corp.example". The words of an address without a dot are those of a name: "Zoe Corp"."""
    local, _, domain = email.strip().rpartition("@")
    if not _words(local) or not _words(domain):
        return False
    if email.replace(" ", "") in name.replace(" ", ""):
        return True
    return "." in domain and f" {' '.join(_words(email))} " in f" {' '.join(_words(name))} "


def is_address(name: str, email: str | None = None) -> bool:
    """Whether a stored name is, or carries, an e-mail address: no name to list or label a non-member by. ``email``, where it is
    known, is the person's own, which is found however it is spelled. In doubt it is one. On purpose:

    - ``zoe@corp`` is one: account names of a directory read so. So is a name somebody writes with an @ inside, as "M@tt".
    - "Dana @ Acme", "Support @Acme" and "Zoe (@zoe)" are names: a space or a bracket before the @, and no dot inside what
      follows. With one, as in "Dana @ Acme.io", it is an address with a space in it.
    - "Zoe at Corp" is a name, and so is "zoe at corp.example" unless that is their own ``email``: people are called so."""
    read = _as_read(name)
    if email and _spells(read, _as_read(email)):
        return True
    parts = read.split("@")
    for before, after in zip(parts, parts[1:], strict=False):
        if not (any(map(str.isalnum, before)) and any(map(str.isalnum, after))):
            continue
        if before[-1] not in _BEGINS or any(map(str.isalnum, after.partition(".")[2])):
            return True
    return False


def _cut(name: str) -> str:
    return name if len(name) <= NAME_MAX_CHARS else name[: NAME_MAX_CHARS - 1] + "…"


def _named(person: Person, viewer: Viewer) -> tuple[str, str]:
    """Their name and their email as ``viewer`` may see them, each empty when there is none to show. Whoever's email is not
    shown, a non-member or a member while the install hides emails, has no name either when the one that is stored is an address."""
    shown = person.member and viewer.shows_member_email
    name = person.name.strip()
    if not shown and is_address(name, person.email):
        name = ""
    return name, person.email if shown else ""


def name_of(person: Person, viewer: Viewer) -> str:
    """What to call the person where a label with its notes is too much: their name, else a member's email. Empty for somebody
    who has neither to show: the caller says in words of its own that there is a person."""
    name, email = _named(person, viewer)
    return name or email


def label_for(person: Person, viewer: Viewer, *, notes: Sequence[str] = ()) -> str:
    """The person as text. A member: their name, with their email while ``viewer`` may see it (the email alone when
    they have no name). A non-member: their name and "not a member", never an email, whatever the node holds.
    ``notes`` tell people with the same label apart (``labels_for``)."""
    name, email = _named(person, viewer)
    shown = [] if person.member else [NOT_A_MEMBER]
    if email and name:
        shown.insert(0, email)
    head = _cut(name) or email or UNNAMED
    shown += notes
    return f"{head} ({', '.join(shown)})" if shown else head


def labels_for(
    people: Sequence[Person], viewer: Viewer, *, apps: Mapping[str, Iterable[str]] | None = None, handles: bool = True,
) -> list[str]:
    """``label_for`` of each of ``people``, read together. People whose labels are equal are told apart by the apps
    their shown records come from (``apps``, by ``Person.key``, taken from the admitted rows only); those still equal,
    by their id when ``handles`` (``find_records`` takes it back as ``person.ids``). Never by an email, never by a
    count of anything the reader cannot see."""
    notes: list[list[str]] = [[] for _ in people]

    def labels() -> list[str]:
        return [label_for(p, viewer, notes=n) for p, n in zip(people, notes, strict=True)]

    def repeated(current: list[str]) -> list[int]:
        return [i for i, text in enumerate(current) if current.count(text) > 1]

    for i in repeated(labels()):
        named = sorted({a for a in (apps or {}).get(people[i].key, ()) if a})
        if named:
            notes[i].append(f"in {', '.join(named)}")
    if handles:
        for i in repeated(labels()):
            notes[i].append(f"id {people[i].ids[0]}")
    return labels()


def person_from_nodes(nodes: Iterable[dict[str, Any]], key: str = "") -> Person:
    """One person of ``nodes`` (``{"id", "collection"?, "name", "email"}``) a caller already grouped: ids sorted, the
    name and the email each the first non-blank one in id order, a member's before an outsider's, so the label does
    not depend on which node was seen first."""
    found = sorted((n for n in nodes if n.get("id")), key=lambda m: (str(m["id"]), str(m.get("collection") or "")))
    members = [n for n in found if n.get("collection") == CollectionNames.USERS.value]

    def first(rows: list[dict[str, Any]], field: str) -> str:
        return next((v.strip() for m in rows if (v := m.get(field) or "") and v.strip()), "")

    email = first(members, "email") or first(found, "email")
    if not key and found:
        key = person_key(email, str(found[0]["id"]), str(found[0].get("collection") or ""))
    return Person(
        key=key,
        ids=tuple(sorted({str(m["id"]) for m in found})),
        name=first(members, "name") or first(found, "name"),
        email=email,
        nodes=tuple(dict.fromkeys((str(m["collection"]), str(m["id"])) for m in found if m.get("collection"))),
    )


def group_people(nodes: Iterable[dict[str, Any]]) -> list[Person]:
    """``{"id", "collection"?, "name", "email"}`` nodes as people (``person_from_nodes``), in first-seen order."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for node in nodes:
        node_id = str(node.get("id") or "")
        if node_id:
            key = person_key(node.get("email"), node_id, str(node.get("collection") or ""))
            grouped.setdefault(key, []).append(node)
    return [person_from_nodes(found, key) for key, found in grouped.items()]


async def people_of(graph: IGraphDBProvider, org_id: str, ids: Iterable[str]) -> list[Person]:
    """The people ``ids`` name in ``org_id``, each with every node of theirs."""
    asked = list(dict.fromkeys(str(i) for i in ids if i))
    if not asked or not org_id:
        return []
    nodes = await graph.get_person_nodes(org_id, asked, limit=MAX_PERSON_NODES)
    people = group_people(nodes)
    logger.debug(
        "person identity org=%s asked=%d nodes=%d people=%d",
        org_id, len(asked), len(nodes), len(people),
    )
    return people


async def non_members(graph: IGraphDBProvider, org_id: str, ids: Iterable[str]) -> set[str]:
    """Those of ``ids`` not shown to belong to a member: no ``users`` node is among the nodes of their person. All of
    them when that cannot be read."""
    asked = set(ids)
    try:
        people = await people_of(graph, org_id, asked)
    except Exception:
        logger.warning("person identity org=%s: membership of %d people not read", org_id, len(asked), exc_info=True)
        return asked
    return asked - {i for p in people if p.member for i in p.ids}


async def expand_person_nodes(graph: IGraphDBProvider, org_id: str, ids: Iterable[str]) -> list[tuple[str, str]]:
    """``(collection, id)`` of every node of the people ``ids`` name, the
    asked ones first. An id that names no node of the org stands for a
    member (``users``), as a person ref's id does: it matches nothing."""
    asked = list(dict.fromkeys(str(i) for i in ids if i))
    people = await people_of(graph, org_id, asked)
    nodes = [n for p in people for n in p.nodes]
    named = {i for _, i in nodes}
    first = [n for n in nodes if n[1] in asked]
    return list(dict.fromkeys([
        *first, *((CollectionNames.USERS.value, i) for i in asked if i not in named), *nodes,
    ]))


__all__ = [
    "MAX_PERSON_NODES",
    "NOT_A_MEMBER",
    "Person",
    "Viewer",
    "expand_person_nodes",
    "group_people",
    "is_address",
    "label_for",
    "labels_for",
    "name_of",
    "non_members",
    "people_of",
    "person_from_nodes",
    "person_key",
]
