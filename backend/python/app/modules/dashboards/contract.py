"""Reading a dashboard definition: contracts/dashboards, version 1.

Two ways in. ``check_draft`` and ``check_stored`` are for whoever writes: one unknown or wrong part refuses the
definition. ``read_stored`` is for whoever shows one: a wrong part inside a tile, or in the query it uses, leaves that
tile unsupported, and anywhere else refuses the whole. Nothing unknown is ignored and nothing missing is filled in.

The words come from the generated constants and from nowhere else, never from the engine or a domain pack: one
definition reads the same on every install. Each part is checked against the generated schema at the end; this file
adds what a schema cannot say, and says which part is wrong and which word is meant. The Node reader
(backend/nodejs/apps/src/modules/dashboards/contract/reader.ts) gives the same answers for a stored definition: a rule
changed here changes there too, with a vector in contracts/dashboards/vectors. Only this reader takes a draft and cleans
it; the other never does, so one text is never composed by two versions of Unicode. Two stored definitions are equal when
their canonical JSON is.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
import unicodedata
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel, ValidationError

from app.modules.dashboards.generated import enums
from app.modules.dashboards.generated.definition import Definition as DefinitionModel
from app.modules.dashboards.generated.query import Query as QueryModel
from app.modules.dashboards.generated.tile import Tile as TileModel
from harness_core.contracts import CanonicalJsonError, canonical_json, validate_contract

if TYPE_CHECKING:
    from app.modules.dashboards.generated.enums import KeyCondition, RefusalCode

SCHEMA_VERSION: Final = 1
MAX_BYTES: Final = 65_536
# A draft may be larger than what is stored of it, but not so large that reading it is work.
_MAX_DRAFT_BYTES: Final = 4 * MAX_BYTES
# Deeper than any definition, shallow enough that neither language runs out of stack.
_MAX_NESTING: Final = 32
_MAX_CONDITIONS: Final = 20
_MAX_DEPTH: Final = 3
_MAX_SAFE: Final = 2**53 - 1

FREE_FIELDS: Final = frozenset(enums.FREE_FIELDS)
VALUE_FIELDS: Final = (*enums.FIXED_FIELDS, *enums.FREE_FIELDS)
RANGE_FIELDS: Final = (*enums.DATE_FIELDS, *enums.NUMBER_FIELDS)
_FIELDS: Final = (*VALUE_FIELDS, *RANGE_FIELDS)
FIXED_VALUES: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType({
    "record_type": enums.RECORD_TYPES,
    "status": enums.STATUSES,
    "priority": enums.PRIORITIES,
    "state_category": enums.STATE_CATEGORIES,
    "deal_outcome": enums.DEAL_OUTCOMES,
})
_ALIASES: Final = MappingProxyType({(kind, other): word for kind, other, word in (a.split(":") for a in enums.ALIASES)})

_NAME: Final = re.compile(r"[a-z][a-z0-9_]{0,31}")
_TILE_ID: Final = re.compile(r"t[1-9][0-9]{0,14}")
_SORT: Final = re.compile(r"(newest|oldest|([a-z_]+) (asc|desc))")
_DAY: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ZERO_OFFSET: Final = re.compile(r"[+-]0+[hdw]")
_LEADING_ZEROS: Final = re.compile(r"([+-])0+")
_RELATIVE: Final = re.compile(r"(now([+-][0-9]{1,5}[hdw])?|today([+-][0-9]{1,5}[dw])?)")
# Control characters, and the marks that turn the direction of what follows or break the line: somebody else's words
# with one of them would change how ours around them read.
REFUSED_CHARACTERS: Final = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]")
_LINE_END: Final = re.compile(r"\r\n?")
_EMPTY_LINES: Final = re.compile(r"\n{3,}")
# Spelled out, not str.strip(): Python and JavaScript disagree on what a space is.
_SPACES: Final = "".join(
    map(chr, (0x20, 0xA0, 0x1680, *range(0x2000, 0x200B), 0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF))
)

# With the spaces and the line feed, what a person sees nothing of. Written out: the two languages know different Unicodes.
HIDDEN: Final = _SPACES + "\n" + "".join(map(chr, (
    0xAD, 0x34F, 0x61C, 0x115F, 0x1160, 0x17B4, 0x17B5, *range(0x180B, 0x1810), *range(0x200B, 0x2010), *range(0x2060, 0x2065),
    *range(0x206A, 0x2070), 0x3164, *range(0xFE00, 0xFE10), 0xFFA0,
)))
# No character comes apart into more than four, so a longer text cannot fit once composed.
_MOST_JOINED: Final = 4

_HEADS: Final = ("field", *enums.KEY_CONDITIONS, "all_of", "any_of", "not")
_FIELD_PARTS: Final = ("in", "from", "to", "missing")

Raw = Any  # a JSON value nobody has checked yet
Json = dict[str, Any]
# A stored tile is known by its id; a draft's new tile has none and is known by its place in the list.
TileRef = str | int
_Check = Callable[[Raw, str], Any]


@dataclass(frozen=True)
class Refusal:
    """Why, and where. ``path`` is made of the contract's part names, positions and the names of queries; any other name
    reads ``?``, whatever it is made of. A query's name is the author's word, so a log line holds the code and the tile,
    never the path. ``use`` is the word that was meant, always one of the contract's."""

    code: RefusalCode
    path: str
    use: str | None = None


class DefinitionRefused(ValueError):
    def __init__(self, refusal: Refusal) -> None:
        super().__init__(refusal.code)
        self.refusal = refusal


class TileNotRunnable(ValueError):
    """A tile the definition does not have, or one this version does not support."""


@dataclass(frozen=True)
class Definition:
    """A definition that was read. ``unsupported`` holds the tiles this version cannot answer, each with the refusal's code.
    What else such a tile says, and what a refused query says, is unchecked text and not in ``data``: there the tile is its
    id alone and the query is left out."""

    data: Json
    unsupported: Mapping[TileRef, RefusalCode] = field(default_factory=lambda: MappingProxyType({}))

    def tile(self, ref: TileRef) -> Json:
        for place, tile in enumerate(self.data["tiles"]):
            if _tile_ref(place, tile) == ref and ref not in self.unsupported:
                return tile
        raise TileNotRunnable("no such tile, or one this version does not support")


@dataclass(frozen=True)
class QueryKey:
    kind: KeyCondition
    id: str


def _tile_ref(place: int, tile: Mapping[str, Any]) -> TileRef:
    return tile.get("id", place)


def check_draft(raw: object, *, issued: frozenset[str] = frozenset()) -> Definition:
    """A definition a person or an agent sends, with its text cleaned as it will be stored. A new tile has no id;
    ``issued`` are the ids its dashboard has given, the only ones it may carry. The ids given afterwards add to the
    size, so what is stored goes through ``check_stored``."""
    return _strict(_read(raw, clean=True, issued=issued))


def check_stored(raw: object) -> Definition:
    """A definition about to be stored: ids on every tile, and every part known."""
    return _strict(_read(raw, clean=False, issued=None))


def read_stored(raw: object) -> Definition:
    """A stored definition, to show: refused as a whole, or read with the tiles this version does not support."""
    return _read(raw, clean=False, issued=None)[0]


def _strict(read: tuple[Definition, list[Refusal]]) -> Definition:
    definition, refusals = read
    if refusals:
        raise DefinitionRefused(refusals[0])
    return definition


def query_conditions(query: Mapping[str, Any]) -> Iterator[Json]:
    """Every condition of a query that was read, groups first."""
    waiting: list[Json] = list(reversed(query["where"]))
    while waiting:
        condition = waiting.pop()
        yield condition
        nested = condition.get("all_of") or condition.get("any_of") or ([condition["not"]] if "not" in condition else [])
        waiting.extend(reversed(nested))


def query_keys(query: Mapping[str, Any]) -> tuple[QueryKey, ...]:
    """Everything a query names by its key, in the order written. ``me`` is no key."""
    return tuple(
        QueryKey(kind, key)
        for condition in query_conditions(query)
        for kind in enums.KEY_CONDITIONS
        if kind in condition
        for key in condition[kind].get("ids", ())
    )


def lost_a_key(query: Mapping[str, Any]) -> bool:
    """Whether a key was taken out of a query, for somebody who may not see what it names. It counts nothing for anybody then:
    without the key it would count something else."""
    return any(condition[kind].get("removed", False) for condition in query_conditions(query)
               for kind in enums.KEY_CONDITIONS if kind in condition)


def _refuse(code: RefusalCode, path: str, use: str | None = None) -> DefinitionRefused:
    return DefinitionRefused(Refusal(code, path, use))


def _join(path: str, name: str) -> str:
    shown = name if name in enums.PART_NAMES else "?"
    return f"{path}.{shown}" if path else shown


def _plain(value: Raw, depth: int = 0) -> Raw:
    """A copy of ``value`` with whole numbers beyond 2^53 rounded, as JavaScript reads them."""
    if depth > _MAX_NESTING:
        raise _refuse("too_deep", "")
    if isinstance(value, dict):
        return {key: _plain(item, depth + 1) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item, depth + 1) for item in value]
    if isinstance(value, int) and abs(value) > _MAX_SAFE:
        try:
            return float(value)
        except OverflowError:
            return math.inf
    return value


def _normal(raw: object) -> tuple[Raw, int]:
    """``raw`` as both languages read it (300.0 is 300), and its size in bytes."""
    plain = _plain(raw)
    try:
        text = canonical_json(plain)
    except CanonicalJsonError:
        raise _refuse("not_json", "") from None
    return json.loads(text), len(text)


def _fits(model: type[BaseModel], value: Raw, path: str) -> None:
    """The generated schema has the last word: a rule this file forgot still refuses."""
    try:
        validate_contract(model, value)
    except ValidationError:
        raise _refuse("wrong_value", path) from None


def _read(raw: object, *, clean: bool, issued: frozenset[str] | None) -> tuple[Definition, list[Refusal]]:
    """The definition, and why each tile that is not supported was refused, in their order."""
    data, size = _normal(raw)
    if not isinstance(data, dict):
        raise _refuse("wrong_value", "")
    if size > (_MAX_DRAFT_BYTES if clean else MAX_BYTES):
        raise _refuse("too_large", "")
    parts = _Parts(clean=clean)
    definition = parts.definition(data)
    _check_ids(definition["tiles"], issued)

    queries: dict[str, Refusal] = {}
    for name, query in definition["queries"].items():
        path = f"queries.{name}"
        try:
            kept = definition["queries"][name] = parts.query(query, path)
            # The schema takes conditions one at a time, so each nested one is held to it as an item of ``where``.
            _fits(QueryModel, {"where": list(query_conditions(kept))}, path)
        except DefinitionRefused as exc:
            queries[name] = exc.refusal

    unsupported: dict[TileRef, Refusal] = {}
    used: set[str] = set()
    for place, tile in enumerate(definition["tiles"]):
        path = f"tiles[{place}]"
        ref = _tile_ref(place, tile)
        named = tile.get("query")
        if isinstance(named, str):
            used.add(named)
        try:
            kept = definition["tiles"][place] = parts.tile(tile, path)
            _fits(TileModel, kept, path)
            if "query" in kept and kept["query"] not in definition["queries"]:
                raise _refuse("unknown_query", f"{path}.query")
        except DefinitionRefused as exc:
            unsupported[ref] = exc.refusal
            continue
        if kept.get("query") in queries:
            unsupported[ref] = queries[kept["query"]]

    # A part that is not understood may use a query in a way this version cannot see, and nothing is shown from one that
    # no supported tile names. So a query nobody uses stops the whole only when every tile is understood.
    for name in () if unsupported else definition["queries"]:
        if name in queries:
            raise DefinitionRefused(queries[name])
        if name not in used:
            raise _refuse("unused_query", f"queries.{name}")
    _fits(DefinitionModel, definition, "")
    if clean and len(canonical_json(definition)) > MAX_BYTES:
        raise _refuse("too_large", "")
    definition["queries"] = {name: query for name, query in definition["queries"].items() if name not in queries}
    definition["tiles"] = [{"id": ref} if (ref := _tile_ref(place, tile)) in unsupported else tile
                           for place, tile in enumerate(definition["tiles"])]
    codes = MappingProxyType({ref: refusal.code for ref, refusal in unsupported.items()})
    return Definition(definition, codes), list(unsupported.values())


def _check_ids(tiles: list[Json], issued: frozenset[str] | None) -> None:
    """Without a sure id a tile cannot be named, so a wrong one refuses the whole."""
    seen: set[str] = set()
    for place, tile in enumerate(tiles):
        path = f"tiles[{place}].id"
        if "id" not in tile:
            if issued is None:
                raise _refuse("missing_part", path)
            continue
        tile_id = tile["id"]
        if issued is None and not (isinstance(tile_id, str) and _TILE_ID.fullmatch(tile_id)):
            raise _refuse("wrong_value", path)
        if issued is not None and not (isinstance(tile_id, str) and tile_id in issued):
            raise _refuse("unknown_tile_id", path)
        if tile_id in seen:
            raise _refuse("repeated", path)
        seen.add(tile_id)


def _folded(word: str) -> str:
    return word.strip(_SPACES).lower().replace(" ", "_").replace("-", "_")


def _meant(kind: str, value: str, words: tuple[str, ...]) -> str | None:
    """The word of ``words`` that ``value`` is another spelling or another name of."""
    by_fold = {_folded(word): word for word in reversed(words)}
    folded = _folded(value)
    if folded in by_fold:
        return by_fold[folded]
    word = _ALIASES.get((kind, folded)) or _ALIASES.get((kind, folded.upper()))
    return word if word in words else None


class _Parts:
    """One method for each part of the contract; each gives back the part as it is kept."""

    def __init__(self, *, clean: bool) -> None:
        self._clean = clean

    # --- shapes ---------------------------------------------------------------------------------------------------

    def _object(self, value: Raw, path: str, required: Mapping[str, _Check], optional: Mapping[str, _Check]) -> Json:
        if not isinstance(value, dict):
            raise _refuse("wrong_value", path)
        checks = {**required, **optional}
        for name in value:
            if name not in checks:
                raise _refuse("unknown_part", _join(path, name))
        for name in required:
            if name not in value:
                raise _refuse("missing_part", _join(path, name))
        return {name: check(value[name], _join(path, name)) for name, check in checks.items() if name in value}

    def _one_of(
        self, value: Raw, path: str, choices: Mapping[str, _Check], fixed: Mapping[str, _Check] | None = None,
    ) -> Json:
        """An object with exactly one of ``choices``, beside ``fixed``."""
        kept = self._object(value, path, fixed or {}, dict.fromkeys(choices, _as_is))
        said = [name for name in choices if name in value]
        if not said:
            raise _refuse("missing_part", _join(path, next(iter(choices))))
        if len(said) > 1:
            raise _refuse("misplaced", _join(path, said[1]))
        return {**kept, said[0]: choices[said[0]](value[said[0]], _join(path, said[0]))}

    def _list(self, value: Raw, path: str, item: _Check, most: int) -> list[Any]:
        if not isinstance(value, list) or not value:
            raise _refuse("wrong_value", path)
        if len(value) > most:
            raise _refuse("too_many", path)
        kept: list[Any] = []
        for place, raw in enumerate(value):
            entry = item(raw, f"{path}[{place}]")
            if entry in kept:
                raise _refuse("repeated", f"{path}[{place}]")
            kept.append(entry)
        return kept

    def _text(self, most: int, *, lines: bool = False, key: bool = False) -> _Check:
        """Plain text of at most ``most`` characters; with ``lines`` it may hold line feeds, one or two in a row. A ``key``
        may be all characters nobody sees, and is refused where a text is cleaned: it names nothing once changed."""

        def check(value: Raw, path: str) -> str:
            if not isinstance(value, str):
                raise _refuse("wrong_value", path)
            text = _LINE_END.sub("\n", value) if lines and self._clean else value
            if REFUSED_CHARACTERS.search(text.replace("\n", "") if lines else text):
                raise _refuse("wrong_value", path)
            # Unicode never changes how characters it has assigned compose, so what is kept here stays composed for ever.
            if self._clean and any(unicodedata.category(letter) == "Cn" for letter in set(text)):
                raise _refuse("wrong_value", path)
            kept = text.strip(_SPACES + "\n" if lines else _SPACES)
            if lines:
                kept = _EMPTY_LINES.sub("\n\n", kept)
            if not kept or ((key or not self._clean) and kept != value):
                raise _refuse("wrong_value", path)
            if not key and not kept.strip(HIDDEN):
                raise _refuse("wrong_value", path)
            if self._clean and len(kept) <= _MOST_JOINED * most:
                composed = unicodedata.normalize("NFC", kept)
                if key and composed != kept:
                    raise _refuse("wrong_value", path)
                kept = composed
            if len(kept) > most:
                raise _refuse("too_long", path)
            return kept

        return check

    # --- the definition -------------------------------------------------------------------------------------------

    def definition(self, data: Json) -> Json:
        if "schemaVersion" not in data:
            raise _refuse("missing_part", "schemaVersion")
        if data["schemaVersion"] is True or data["schemaVersion"] != SCHEMA_VERSION:
            raise _refuse("unsupported_version", "schemaVersion")
        return self._object(data, "", {
            "schemaVersion": _as_is,
            "title": self._text(200),
            "layout": _word("layout", ("grid",)),
            "timezone": _word("timezone", ("viewer", *enums.TIME_ZONES)),
            "weekStartsOn": _word("week_start", enums.WEEK_STARTS),
            "refreshSeconds": _refresh,
            "queries": lambda value, path: self._queries(value, path, data["tiles"]),
            "tiles": self._tiles,
        }, {})

    def _queries(self, value: Raw, path: str, tiles: Raw) -> Json:
        if isinstance(tiles, list) and tiles and all(isinstance(t, dict) and t.get("type") == "text" for t in tiles):
            # Whatever is written here: a page of notes needs a tile that shows records, not a query nothing uses.
            raise _refuse("missing_part", path)
        if not isinstance(value, dict) or not value:
            raise _refuse("wrong_value", path)
        if not all(_NAME.fullmatch(name) for name in value):
            raise _refuse("wrong_value", f"{path}.?")
        if len(value) > 12:
            raise _refuse("too_many", path)
        for name, query in value.items():
            if not isinstance(query, dict):
                raise _refuse("wrong_value", f"{path}.{name}")
        return dict(value)

    def _tiles(self, value: Raw, path: str) -> list[Json]:
        if not isinstance(value, list) or not value:
            raise _refuse("wrong_value", path)
        if len(value) > 12:
            raise _refuse("too_many", path)
        for place, tile in enumerate(value):
            if not isinstance(tile, dict):
                raise _refuse("wrong_value", f"{path}[{place}]")
        return list(value)

    # --- tiles ----------------------------------------------------------------------------------------------------

    def tile(self, tile: Json, path: str) -> Json:
        if "type" not in tile:
            raise _refuse("missing_part", f"{path}.type")
        kind = _word("tile_type", enums.TILE_TYPES)(tile["type"], f"{path}.type")
        required: dict[str, _Check] = {
            "type": _as_is,
            "title": self._text(200),
            "width": _word("width", enums.TILE_WIDTHS),
        }
        optional: dict[str, _Check] = {"id": _as_is}
        if kind == "text":
            required["text"] = self._text(1000, lines=True)
        else:
            required["query"] = _query_name
        if kind == "number":
            optional["measure"] = self._measure
        elif kind == "table":
            required |= {"columns": self._columns, "sort": _sort, "rows": _whole(1, 50)}
        elif kind == "bar":
            required["group_by"] = self._bars
        elif kind == "line":
            required["group_by"] = self._months
        return self._object(tile, path, required, optional)

    def _measure(self, value: Raw, path: str) -> Json:
        return self._object(value, path, {"op": _word("op", enums.MEASURE_OPS), "field": _field(enums.NUMBER_FIELDS, "not_offered")}, {})

    def _columns(self, value: Raw, path: str) -> list[str]:
        return self._list(value, path, _field(("title", *_FIELDS), "not_offered"), 8)

    def _bars(self, value: Raw, path: str) -> Json:
        return self._one_of(value, path, {
            "field": _field(VALUE_FIELDS, "not_offered"), "person_role": _word("role", enums.PERSON_ROLES),
        })

    def _months(self, value: Raw, path: str) -> Json:
        return self._object(value, path, {"month": _field(enums.DATE_FIELDS, "not_offered")}, {})

    # --- queries --------------------------------------------------------------------------------------------------

    def query(self, query: Json, path: str) -> Json:
        where = self._object(query, path, {"where": _as_is}, {})["where"]
        if not isinstance(where, list):
            raise _refuse("wrong_value", f"{path}.where")
        count = _Counter(f"{path}.where")
        return {"where": [self._condition(c, f"{path}.where[{i}]", 1, count) for i, c in enumerate(where)]}

    def _condition(self, value: Raw, path: str, depth: int, count: _Counter) -> Json:
        count.condition()
        if not isinstance(value, dict):
            raise _refuse("wrong_value", path)
        for name in value:
            if name in enums.NOT_OFFERED:
                raise _refuse("not_offered", f"{path}.{name}")
            if name not in _HEADS and name not in _FIELD_PARTS:
                raise _refuse("unknown_part", _join(path, name))
        heads = [name for name in _HEADS if name in value]
        if not heads:
            raise _refuse("missing_part", f"{path}.field")
        if len(heads) > 1:
            raise _refuse("misplaced", f"{path}.{heads[1]}")
        head = heads[0]
        if head == "field":
            return self._field_condition(value, path)
        if head in ("container", "parent"):
            if depth > 1:
                raise _refuse("misplaced", f"{path}.{head}")
            count.only_one(head, f"{path}.{head}")
        elif head != "person" and depth >= _MAX_DEPTH:
            raise _refuse("too_deep", path)

        def nested(inner: Raw, at: str) -> Json:
            return self._condition(inner, at, depth + 1, count)

        def group(inner: Raw, at: str) -> list[Json]:
            if not isinstance(inner, list) or not inner:
                raise _refuse("wrong_value", at)
            return [nested(c, f"{at}[{i}]") for i, c in enumerate(inner)]

        checks: dict[str, _Check] = {
            "person": self._person, "container": self._container, "parent": self._parent,
            "all_of": group, "any_of": group, "not": nested,
        }
        return self._object(value, path, {head: checks[head]}, {})

    def _keys(self, value: Raw, path: str) -> list[str]:
        return self._list(value, path, self._text(200, key=True), 20)

    def _keyed(self, value: Raw, path: str, choices: dict[str, _Check], fixed: dict[str, _Check] | None = None) -> Json:
        """Exactly one of ``choices``; or, where a key was taken out, the mark of that and whichever keys stayed."""
        if not isinstance(value, dict) or "removed" not in value:
            return self._one_of(value, path, choices, fixed)
        if any(name in value for name in choices if name != "ids"):
            raise _refuse("misplaced", f"{path}.removed")
        return self._object(value, path, {**(fixed or {}), "removed": _taken_out}, {"ids": choices["ids"]})

    def _container(self, value: Raw, path: str) -> Json:
        return self._keyed(value, path, {"ids": self._keys})

    def _parent(self, value: Raw, path: str) -> Json:
        return self._keyed(value, path, {"ids": self._keys, "missing": _flag})

    def _person(self, value: Raw, path: str) -> Json:
        return self._keyed(
            value, path, {"is": _me, "ids": self._people, "missing": _flag}, {"role": _word("role", enums.PERSON_ROLES)})

    def _people(self, value: Raw, path: str) -> list[str]:
        people = self._keys(value, path)
        for i, key in enumerate(people):
            # The record query reads "me" in any capitals as whoever asks: under ``ids`` it would be somebody else for each reader.
            if key.casefold() == "me":
                raise _refuse("misplaced", f"{path}[{i}]", "is")
        return people

    def _field_condition(self, value: Json, path: str) -> Json:
        name = _field(_FIELDS, "misplaced")(value["field"], f"{path}.field")
        said = [part for part in _FIELD_PARTS if part in value]
        if "missing" in said:
            allowed: tuple[str, ...] = ("missing",)
        elif name in VALUE_FIELDS:
            allowed = ("in",)
        else:
            allowed = ("from", "to")
        for part in said:
            if part not in allowed:
                raise _refuse("misplaced", f"{path}.{part}")
        if not said:
            raise _refuse("missing_part", f"{path}.{allowed[0]}")
        bound = _day_bound if name in enums.CALENDAR_DATE_FIELDS else _moment_bound if name in enums.MOMENT_FIELDS else _number_bound
        entry = self._text(200) if name in FREE_FIELDS else _word(name, FIXED_VALUES.get(name, ()))

        def values(inner: Raw, at: str) -> list[str]:
            return self._list(inner, at, entry, 100)

        checks: dict[str, _Check] = {"in": values, "from": bound, "to": bound, "missing": _flag}
        kept = {part: checks[part](value[part], f"{path}.{part}") for part in said}
        if "from" in kept and "to" in kept and _reversed(kept["from"], kept["to"]):
            raise _refuse("wrong_value", f"{path}.to")
        return {"field": name, **kept}


class _Counter:
    """What one query may hold only so many of."""

    def __init__(self, path: str) -> None:
        self._path = path
        self._conditions = 0
        self._heads: set[str] = set()

    def condition(self) -> None:
        self._conditions += 1
        if self._conditions > _MAX_CONDITIONS:
            raise _refuse("too_many", self._path)

    def only_one(self, head: str, path: str) -> None:
        if head in self._heads:
            raise _refuse("too_many", path)
        self._heads.add(head)


def _as_is(value: Raw, _path: str) -> Raw:
    return value


def _word(kind: str, words: tuple[str, ...]) -> _Check:
    def check(value: Raw, path: str) -> str:
        if not isinstance(value, str):
            raise _refuse("wrong_value", path)
        if value in words:
            return value
        use = _meant(kind, value, words)
        raise _refuse("not_canonical" if use is not None else "wrong_value", path, use)

    return check


def _field(words: tuple[str, ...], key_code: RefusalCode) -> _Check:
    """A field of ``words``. What names something by key is not one: ``key_code`` says so."""
    known = _word("field", words)

    def check(value: Raw, path: str) -> str:
        if value in enums.KEY_CONDITIONS:
            raise _refuse(key_code, path, value if key_code == "misplaced" else None)
        if isinstance(value, str) and (value in enums.NOT_OFFERED or "/" in value):
            raise _refuse("not_offered", path)
        return known(value, path)

    return check


def _query_name(value: Raw, path: str) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise _refuse("wrong_value", path)
    return value


def _sort(value: Raw, path: str) -> str:
    if not isinstance(value, str):
        raise _refuse("wrong_value", path)
    if _sortable(value):
        return value
    if (found := _SORT.fullmatch(value)) and found[2] in enums.NOT_OFFERED:
        raise _refuse("not_offered", path)
    use = " ".join(word for word in value.lower().split(" ") if word)
    raise _refuse("not_canonical", path, use) if _sortable(use) else _refuse("wrong_value", path)


def _sortable(value: str) -> bool:
    found = _SORT.fullmatch(value)
    return found is not None and (found[2] is None or found[2] in RANGE_FIELDS)


def _whole(least: int, most: int) -> _Check:
    def check(value: Raw, path: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not least <= value <= most:
            raise _refuse("wrong_value", path)
        return value

    return check


def _refresh(value: Raw, path: str) -> int | None:
    return None if value is None else _whole(60, 3600)(value, path)


def _flag(value: Raw, path: str) -> bool:
    if not isinstance(value, bool):
        raise _refuse("wrong_value", path)
    return value


def _taken_out(value: Raw, path: str) -> bool:
    if value is not True:
        raise _refuse("wrong_value", path)
    return True


def _me(value: Raw, path: str) -> str:
    if value != "me":
        raise _refuse("wrong_value", path)
    return "me"


def _number_bound(value: Raw, path: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not -_MAX_SAFE <= value <= _MAX_SAFE:
        raise _refuse("wrong_value", path)
    return value


def _day_bound(value: Raw, path: str) -> str:
    """A bound on a day of the calendar. An instant is a day off there for a person far from Greenwich."""
    if isinstance(value, str) and value.startswith("now") and _RELATIVE.fullmatch(value):
        raise _refuse("not_offered", path, "today")
    return _moment_bound(value, path)


def _moment_bound(value: Raw, path: str) -> str:
    if isinstance(value, str) and _RELATIVE.fullmatch(value):
        use = _LEADING_ZEROS.sub(r"\1", _ZERO_OFFSET.sub("", value))
        if use != value:
            raise _refuse("not_canonical", path, use)
        return value
    if isinstance(value, str) and _DAY.fullmatch(value) and _is_day(value):
        return value
    return _word("calendar_word", enums.CALENDAR_WORDS)(value, path)


def _reversed(low: str | float, high: str | float) -> bool:
    """Two numbers or two written days the wrong way round. A relative bound moves, so it is compared with nothing."""
    if isinstance(low, str):
        return bool(_DAY.fullmatch(low) and _DAY.fullmatch(str(high))) and low > str(high)
    return low > high  # type: ignore[operator]


def _is_day(value: str) -> bool:
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        return False
    return True


__all__ = [
    "FIXED_VALUES",
    "FREE_FIELDS",
    "HIDDEN",
    "MAX_BYTES",
    "REFUSED_CHARACTERS",
    "SCHEMA_VERSION",
    "Definition",
    "DefinitionRefused",
    "QueryKey",
    "Refusal",
    "TileNotRunnable",
    "TileRef",
    "check_draft",
    "check_stored",
    "lost_a_key",
    "query_conditions",
    "query_keys",
    "read_stored",
]
