"""The words of a dashboard: its calendar words as days, and what each tile counts in a sentence.

A sentence is written here from the definition and never by its author. It is a list of ``Word``: our own words, words
the author wrote (``value``) and keys. ``named`` puts the names a reader may see in place of the keys and keeps the kinds
apart, for a screen to draw them apart; ``render`` is the same as one text. Two queries share that text only when they are
the same but for characters dropped or replaced here inside a value or a name, or when the things they name share a name.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal
from zoneinfo import ZoneInfo

from app.modules.dashboards.contract import (
    FREE_FIELDS,
    HIDDEN,
    REFUSED_CHARACTERS,
    Definition,
    QueryKey,
    TileRef,
)
from app.modules.dashboards.generated.enums import (
    CALENDAR_WORDS,
    DATE_FIELDS,
    TIME_ZONES,
    KeyCondition,
)
from app.modules.retrieval.record_fields import FIELDS
from app.modules.retrieval.record_query.relative_time import TimeAnchor

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

# As many groups, or months, as the record query gives for one question; a chart says when there were more.
GROUPS: Final = 20

_FIRST_WEEKDAY: Final[Mapping[str, int]] = {"monday": 0, "sunday": 6, "saturday": 5}
_WEEKDAYS: Final = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_RELATIVE: Final = re.compile(r"(now|today)(?:([+-])([0-9]+)([hdw]))?")
_UNITS: Final = {"h": "hour", "d": "day", "w": "week"}
_LONGEST_NAME: Final = 200
# Around a value or a name, inside its quote marks: the direction of its letters ends with it.
_ISOLATE, _END_ISOLATE = chr(0x2068), chr(0x2069)
_INNER_QUOTES: Final = str.maketrans("“”", "‘’")
_MEASURES: Final = {"sum": "The sum of", "min": "The smallest", "max": "The largest", "avg": "The average"}


class UnknownTimeZone(ValueError):
    pass


def request_anchor(now_ms: int, zone: str) -> TimeAnchor:
    """The one clock and zone every date of a request is read at. A zone outside the contract's list is refused:
    read as UTC it would move "today" without a word."""
    if zone not in TIME_ZONES:
        raise UnknownTimeZone("unknown time zone")
    return TimeAnchor(now_ms, ZoneInfo(zone))


def date_bound(bound: str, anchor: TimeAnchor, week_starts_on: str) -> str:
    """``bound`` as the record query reads it: a calendar word becomes so many days from today."""
    if bound not in CALENDAR_WORDS:
        return bound
    today = anchor.today()
    if bound.endswith("week"):
        first = today - dt.timedelta(days=(today.weekday() - _FIRST_WEEKDAY[week_starts_on]) % 7)
        day = first if bound == "start_of_week" else first + dt.timedelta(days=6)
    else:
        first = today.replace(day=1)
        next_month = (first + dt.timedelta(days=32)).replace(day=1)
        day = first if bound == "start_of_month" else next_month - dt.timedelta(days=1)
    return f"today{(day - today).days:+d}d"


@dataclass(frozen=True)
class Word:
    """A piece of a sentence. ``plain`` is ours, ``value`` the author's, ``maker`` whoever a report was counted for, anything
    else the key of such a thing or, from ``named``, its name."""

    text: str
    kind: Literal["plain", "value", "maker"] | KeyCondition = "plain"


Words = tuple[Word, ...]

# Whom a sentence counts for, as it says it to themselves. One that somebody else will read names them.
YOU: Final = Word("you")
# Somebody whose name the reader is not shown.
A_PERSON: Final = Word("a person")


NameOf = Callable[[QueryKey], str | None]


def named(words: Iterable[Word], name_of: NameOf) -> Words:
    """The sentence with names in place of keys. ``name_of`` gives the name of a key, or None when the reader may not open
    the thing: then our own words say so, and the key is not shown. They also say when a name would show nothing."""

    def shown(word: Word) -> Word:
        if word.kind in ("plain", "value", "maker"):
            return word
        name = name_of(QueryKey(word.kind, word.text))
        if name is None:
            return Word("something you can't open")
        kept = REFUSED_CHARACTERS.sub("", name)  # anybody may have written it at its source, so it is held to what a value is
        if not kept[:_LONGEST_NAME].strip(HIDDEN):
            return Word("something without a name")
        return Word(kept if len(kept) <= _LONGEST_NAME else f"{kept[:_LONGEST_NAME]}…", word.kind)

    return tuple(map(shown, words))


def render(words: Iterable[Word], name_of: NameOf) -> str:
    """The sentence as one text, for a tool's result and for a screen reader. Whatever is not ours stands between quote
    marks that nothing inside them can close."""
    return "".join(
        word.text if word.kind == "plain" else f"“{_ISOLATE}{word.text.translate(_INNER_QUOTES)}{_END_ISOLATE}”"
        for word in named(words, name_of)
    )


def query_words(query: Mapping[str, Any], week_starts_on: str, asker: Word = YOU) -> Words:
    """Which records a query is about, counted for ``asker``."""
    if not query["where"]:
        return _about("every record ", asker, " can open")
    return (Word("records where "), *_joined((_condition(c, week_starts_on, asker) for c in query["where"]), " and "))


def tile_words(definition: Definition, ref: TileRef, asker: Word = YOU) -> Words:
    """What one tile shows ``asker``; a text tile asks for nothing and has none. Raises TileNotRunnable for a tile that has
    no answer."""
    tile = definition.tile(ref)
    if tile["type"] == "text":
        return ()
    before, after = _view(tile)
    records = query_words(definition.data["queries"][tile["query"]], definition.data["weekStartsOn"], asker)
    return (Word(before), *records, *((Word(after),) if after else ()))


def _view(tile: Mapping[str, Any]) -> tuple[str, str]:
    if tile["type"] == "table":
        columns = ", ".join(_label(name) for name in tile["columns"])
        return "A list of ", f"; columns: {columns}; {_order(tile['sort'])}; {tile['rows']} a page"
    if measure := tile.get("measure"):
        return f"{_MEASURES[measure['op']]} {_label(measure['field'])} of ", ""
    if "group_by" not in tile:
        return "The number of ", ""
    ((kind, name),) = tile["group_by"].items()
    if kind == "month":
        return "The number of ", f", for each month of {_label(name)} (UTC); at most {GROUPS} months in a row, the latest"
    several = kind == "person_role" or FIELDS[name].multi
    return "The number of ", (
        f", for each {_label(name)}; at most the {GROUPS} with the most records"
        + ("; a record with several is counted under each" if several else "")
    )


def _order(sort: str) -> str:
    name, _, way = sort.partition(" ")
    if not way:
        return f"{name} first"
    ends = {"asc": "earliest", "desc": "latest"} if name in DATE_FIELDS else {"asc": "lowest", "desc": "highest"}
    return f"by {_label(name)}, {ends[way]} first"


def _label(name: str) -> str:
    return name.replace("_", " ")


def _joined(parts: Iterable[Words], by: str) -> Words:
    out: list[Word] = []
    for part in parts:
        if out:
            out.append(Word(by))
        out.extend(part)
    return tuple(out)


def _listed(kind: Literal["plain", "value"] | KeyCondition, texts: list[str]) -> Words:
    several = (Word("one of "),) if len(texts) > 1 else ()
    return (*several, *_joined(((Word(text, kind),) for text in texts), ", "))


def _keyed(kind: KeyCondition, named: Mapping[str, Any]) -> Words:
    """The keys of a condition, and that one was taken out; how many is not known."""
    if not named.get("removed", False):
        return _listed(kind, named["ids"])
    return _joined((*((Word(key, kind),) for key in named.get("ids", ())), (Word("something that was taken out"),)), ", ")


def _about(before: str, asker: Word, after: str = "") -> Words:
    if asker.kind == "plain":
        return (Word(f"{before}{asker.text}{after}"),)
    return (Word(before), asker, *((Word(after),) if after else ()))


def _condition(condition: Mapping[str, Any], week: str, asker: Word) -> Words:
    if "field" in condition:
        return _field_condition(condition, week)
    if "person" in condition:
        return _person(condition["person"], asker)
    if "container" in condition:
        return (Word("it is inside "), *_keyed("container", condition["container"]))
    if "parent" in condition:
        parent = condition["parent"]
        if "missing" in parent:
            return _about("it has no parent " if parent["missing"] else "it has a parent ", asker, " can open")
        return (Word("it is directly under "), *_keyed("parent", parent))
    if "not" in condition:
        return (Word("not ("), *_condition(condition["not"], week, asker), Word(")"))
    ((kind, group),) = condition.items()
    by = " and " if kind == "all_of" else " or "
    # One condition alone has no "and" or "or" to say which kind of group it is.
    opening = "(" if len(group) > 1 else f"({_label(kind)}: "
    return (Word(opening), *_joined((_condition(c, week, asker) for c in group), by), Word(")"))


def _person(person: Mapping[str, Any], asker: Word) -> Words:
    role = _label(person["role"])
    if "missing" in person:
        return (Word(f"{'nobody' if person['missing'] else 'somebody'} is {role}"),)
    if "is" in person:
        return _about(f"{role} is ", asker)
    return (Word(f"{role} is "), *_keyed("person", person))


def _field_condition(condition: Mapping[str, Any], week: str) -> Words:
    name = condition["field"]
    label = f"{_label(name)} is "
    if "missing" in condition:
        return (Word(label + ("empty" if condition["missing"] else "filled in")),)
    if "in" in condition:
        if name in FREE_FIELDS:
            return (Word(label), *_listed("value", condition["in"]), Word(" (capital letters ignored)"))
        return (Word(label), *_listed("plain", condition["in"]))
    dated = name in DATE_FIELDS
    ends = {side: _day(condition[side], name, week) if dated else str(condition[side])
            for side in ("from", "to") if side in condition}
    if len(ends) == 2:
        return (Word(f"{label}from {ends['from']} through {ends['to']}"),)
    if "from" in ends:
        return (Word(f"{label}{'no earlier than' if dated else 'at least'} {ends['from']}"),)
    return (Word(f"{label}{'no later than' if dated else 'at most'} {ends['to']}"),)


def _day(bound: str, field: str, week: str) -> str:
    if bound in CALENDAR_WORDS:
        end, _, of = bound.split("_")
        first = _FIRST_WEEKDAY[week]
        weekday = f" ({_WEEKDAYS[first if end == 'start' else (first + 6) % 7]})" if of == "week" else ""
        return f"the {'first' if end == 'start' else 'last'} day of this {of}{weekday}"
    if moved := _RELATIVE.fullmatch(bound):
        base, sign, count, unit = moved.groups()
        if sign is None:
            return base
        return f"{count} {_UNITS[unit]}{'' if count == '1' else 's'} {'before' if sign == '-' else 'after'} {base}"
    # A written day is a calendar date for a field that holds one, and a day of UTC for a moment.
    return bound if FIELDS[field].calendar_dates else f"{bound} (UTC)"


__all__ = [
    "A_PERSON",
    "CALENDAR_WORDS",
    "GROUPS",
    "YOU",
    "UnknownTimeZone",
    "Word",
    "Words",
    "date_bound",
    "named",
    "query_words",
    "render",
    "request_anchor",
    "tile_words",
]
