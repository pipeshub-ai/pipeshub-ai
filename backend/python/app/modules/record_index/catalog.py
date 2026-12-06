"""The attribute catalog: every attribute a record may carry beyond the core
fields, where it comes from, and who may see it. See ``docs/record-index.md``.

An org can have thousands of attributes (each tool's custom fields, each domain
pack's). None of them is listed to the model: ``find_records`` ``describe``
looks one up by name when a question needs it (:meth:`AttributeCatalog.search`),
and only among the sources the asker can read.

A key is ``<scope>/<field id>``: the connector instance for a source's own field
(two Jira sites may both have ``customfield_10016``, meaning different things),
or ``*`` for an attribute a domain pack defines across sources. Keys never hold
``=``, the separator of the index's ``key=value`` keywords.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from enum import Enum
from typing import Protocol

#: The scope of an attribute a domain pack defines for every source.
ANY_SOURCE = "*"
KEY_SEPARATOR = "/"
#: Matches returned per lookup; a lookup is a question about one attribute, not a listing.
MAX_MATCHES = 10
_TOKEN = re.compile(r"[a-z0-9]+")
#: How alike a misspelt name and a label must read (difflib ratio) to be offered as the closest attribute.
CLOSEST_CUTOFF = 0.75


class AttributeType(str, Enum):
    KEYWORD = "keyword"
    NUMBER = "number"
    DATE = "date"  # epoch ms


class Visibility(str, Enum):
    """Who may see an attribute's values.

    RECORD: whoever may read the record. RESTRICTED: the source restricts the field
    per user (Salesforce field-level security); such values are never indexed and
    the attribute is never shown until field grants are synced."""

    RECORD = "record"
    RESTRICTED = "restricted"


class InvalidAttribute(ValueError):
    pass


def attribute_key(scope: str, field_id: str) -> str:
    key = f"{scope}{KEY_SEPARATOR}{field_id}"
    if not scope or not field_id or "=" in key or any(c.isspace() for c in key):
        raise InvalidAttribute(f"not an attribute key: {key!r}")
    return key


@dataclass(frozen=True)
class AttributeDefinition:
    """One attribute. ``origin`` is ``connector`` or ``pack:<name>``."""

    key: str
    label: str
    type: AttributeType
    connector_name: str
    connector_id: str
    origin: str = "connector"
    description: str = ""
    visibility: Visibility = Visibility.RECORD
    aliases: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        scope, sep, field_id = self.key.partition(KEY_SEPARATOR)
        if not sep:
            raise InvalidAttribute(f"{self.key!r} has no scope")
        attribute_key(scope, field_id)
        if scope != self.connector_id:
            raise InvalidAttribute(f"{self.key!r} is not scoped to its connector {self.connector_id!r}")
        if not self.label.strip():
            raise InvalidAttribute(f"{self.key!r} has no label")

    @property
    def field_id(self) -> str:
        return self.key.partition(KEY_SEPARATOR)[2]


@dataclass(frozen=True)
class AttributeMatch:
    definition: AttributeDefinition
    score: float


class CatalogStore(Protocol):
    """Where an org's definitions persist, one set per scope (connector instance or ``*``)."""

    async def load(self, org_id: str) -> list[AttributeDefinition]: ...

    async def save_scope(self, org_id: str, scope: str, definitions: Sequence[AttributeDefinition]) -> None: ...


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text.lower().replace("_", " "))


def _score(query: list[str], phrase: str, d: AttributeDefinition) -> float:
    """Exact label (or alias) first; then labels holding every query word, ranked by the words found
    whole, the query read as a phrase in the label, and how little of the label is left over; then
    words found only in the field id or description. Zero: some query word is nowhere."""
    label_words = _tokens(d.label)
    label = " ".join(label_words)
    if phrase == label or phrase in (" ".join(_tokens(a)) for a in d.aliases):
        return 100.0
    named = label_words + [w for a in d.aliases for w in _tokens(a)]
    other = _tokens(d.field_id) + _tokens(d.description)
    hits = 0.0
    in_label = 0
    for q in query:
        if q in named:
            hits, in_label = hits + 3, in_label + 1
        elif any(w.startswith(q) for w in named):
            hits, in_label = hits + 2, in_label + 1
        elif any(w == q or w.startswith(q) for w in other):
            hits += 1
        else:
            return 0.0
    score = 10.0 + hits / len(query)
    if in_label:
        score += 2.0 * (phrase in label) + in_label / max(len(label_words), 1)
    return score


@dataclass
class AttributeCatalog:
    """An org's catalog in memory, loaded from a ``CatalogStore``."""

    org_id: str
    definitions: dict[str, AttributeDefinition] = field(default_factory=dict)

    def add(self, definitions: Iterable[AttributeDefinition]) -> None:
        for d in definitions:
            self.definitions[d.key] = d

    def get(self, key: str) -> AttributeDefinition | None:
        return self.definitions.get(key)

    def visible(self, readable_connectors: Iterable[str]) -> list[AttributeDefinition]:
        """Definitions whose values the asker could see on some record: from a connector they read
        (or a pack's attribute, whose values sit on records of those connectors), never a restricted one."""
        readable = set(readable_connectors)
        return [d for d in self.definitions.values()
                if d.visibility is Visibility.RECORD and (d.connector_id in readable or d.connector_id == ANY_SOURCE)]

    def search(self, text: str, readable_connectors: Iterable[str], *, limit: int = MAX_MATCHES) -> list[AttributeMatch]:
        query = _tokens(text)
        if not query:
            return []
        phrase = " ".join(query)
        scored = [AttributeMatch(d, s) for d in self.visible(readable_connectors) if (s := _score(query, phrase, d)) > 0]
        scored.sort(key=lambda m: (-m.score, m.definition.label.lower(), m.definition.key))
        return scored[:limit]

    def closest(self, text: str, readable_connectors: Iterable[str], *, limit: int = MAX_MATCHES) -> list[AttributeMatch]:
        """For a name ``search`` finds nothing: the visible attributes it is a misspelling of."""
        return closest_by_spelling(text, self.visible(readable_connectors), limit=limit)


def closest_by_spelling(text: str, definitions: Iterable[AttributeDefinition], *, limit: int) -> list[AttributeMatch]:
    """Definitions whose label or alias reads like ``text`` despite misspelling, most alike first."""
    phrase = " ".join(_tokens(text))
    if not phrase:
        return []
    scored: list[AttributeMatch] = []
    matcher = SequenceMatcher(None, phrase)
    for d in definitions:
        best = 0.0
        for name in (d.label, *d.aliases):
            matcher.set_seq2(" ".join(_tokens(name)))
            # Both quick ratios bound the full one from above, so a name either can put below the cutoff cannot
            # match: only the few left are compared in full, and the answer is the same.
            if matcher.real_quick_ratio() >= CLOSEST_CUTOFF and matcher.quick_ratio() >= CLOSEST_CUTOFF:
                best = max(best, matcher.ratio())
        if best >= CLOSEST_CUTOFF:
            scored.append(AttributeMatch(d, best))
    scored.sort(key=lambda m: (-m.score, m.definition.label.lower(), m.definition.key))
    return scored[:limit]


class InMemoryCatalogStore:
    def __init__(self) -> None:
        self._scopes: dict[str, dict[str, list[AttributeDefinition]]] = {}

    async def load(self, org_id: str) -> list[AttributeDefinition]:
        return [d for defs in self._scopes.get(org_id, {}).values() for d in defs]

    async def save_scope(self, org_id: str, scope: str, definitions: Sequence[AttributeDefinition]) -> None:
        self._scopes.setdefault(org_id, {})[scope] = list(definitions)


#: Seconds a loaded catalog is reused before the store is read again.
CATALOG_CACHE_SECONDS = 60.0


class CatalogCache:
    """One catalog per org, reloaded at most every ``CATALOG_CACHE_SECONDS``."""

    def __init__(self, store: CatalogStore, *, ttl: float = CATALOG_CACHE_SECONDS) -> None:
        self._store = store
        self._ttl = ttl
        self._cached: dict[str, tuple[float, AttributeCatalog]] = {}
        self._loading: dict[str, asyncio.Lock] = {}

    def _fresh(self, org_id: str) -> AttributeCatalog | None:
        hit = self._cached.get(org_id)
        return hit[1] if hit is not None and time.monotonic() - hit[0] < self._ttl else None

    async def catalog(self, org_id: str) -> AttributeCatalog:
        """The org's catalog; a failed read raises and caches nothing. Lookups that miss together share one read."""
        if (hit := self._fresh(org_id)) is not None:
            return hit
        async with self._loading.setdefault(org_id, asyncio.Lock()):
            if (hit := self._fresh(org_id)) is not None:
                return hit
            catalog = AttributeCatalog(org_id)
            catalog.add(await self._store.load(org_id))
            self._cached[org_id] = (time.monotonic(), catalog)
            return catalog

    def invalidate(self, org_id: str) -> None:
        self._cached.pop(org_id, None)


def definitions_to_rows(definitions: Iterable[AttributeDefinition]) -> list[dict[str, object]]:
    return [{"key": d.key, "label": d.label, "type": d.type.value, "connectorName": d.connector_name,
             "connectorId": d.connector_id, "origin": d.origin, "description": d.description,
             "visibility": d.visibility.value, "aliases": list(d.aliases)} for d in definitions]


def definitions_from_rows(rows: object) -> list[AttributeDefinition]:
    """Rows a store returned; an unreadable row is dropped, never guessed."""
    out: list[AttributeDefinition] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping):
            continue
        try:
            out.append(AttributeDefinition(
                key=str(row["key"]), label=str(row["label"]), type=AttributeType(row["type"]),
                connector_name=str(row.get("connectorName") or ""), connector_id=str(row["connectorId"]),
                origin=str(row.get("origin") or "connector"), description=str(row.get("description") or ""),
                visibility=Visibility(row.get("visibility") or Visibility.RECORD.value),
                aliases=tuple(str(a) for a in row.get("aliases") or ()),
            ))
        except (KeyError, ValueError):
            continue
    return out
