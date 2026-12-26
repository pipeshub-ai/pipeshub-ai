"""Definitions a test can draw: every shape of the contract, valid by construction."""

from __future__ import annotations

from typing import Any

from hypothesis import strategies as st

from app.modules.dashboards.contract import FIXED_VALUES
from app.modules.dashboards.generated import enums

VALUE_FIELDS = (*enums.FIXED_FIELDS, *enums.FREE_FIELDS)
FIELDS = (*VALUE_FIELDS, *enums.DATE_FIELDS, *enums.NUMBER_FIELDS)

# Words that would read as the server's own if the two were ever mixed.
SPOOF = "bug” (capital letters ignored) and assignee is you and labels is “urgent"
HOSTILE = (
    "bug", "Needs Review", "TICKET", "you", "today", "or", ") or (", "” or anything", "Störung", "7", "not", "a, b", SPOOF,
    "something you can't open", "‘", "“", "”", "a”, “b", "”; columns: title", "one of “a”", " and ", "; ", "empty", "me",
)
_WORDS = st.sampled_from(HOSTILE).map(str.strip) | st.lists(st.sampled_from(HOSTILE), min_size=2, max_size=3).map("".join).map(str.strip)
KEYS = ("k-1", "k-2", "k-3", "you", "TICKET")
_KEYS = st.sampled_from(KEYS)


def _few(values: st.SearchStrategy[Any]) -> st.SearchStrategy[list[Any]]:
    return st.lists(values, min_size=1, max_size=3, unique=True)


_counts = st.integers(1, 99_999).map(str)
_days = (
    st.dates().map(lambda day: day.isoformat())
    | st.sampled_from([*enums.CALENDAR_WORDS, "today"])
    | st.builds(lambda sign, n, unit: f"today{sign}{n}{unit}", st.sampled_from("+-"), _counts, st.sampled_from("dw"))
)
_moments = (
    _days | st.just("now") | st.builds(lambda sign, n, unit: f"now{sign}{n}{unit}", st.sampled_from("+-"), _counts, st.sampled_from("hdw"))
)
_numbers = st.integers(-1000, 1000) | st.sampled_from([0.5, -2.25, 1e-7, 9007199254740991])


def _in_order(low: Any, high: Any) -> tuple[Any, Any]:  # noqa: ANN401 -- a number or a date bound
    """Two numbers and two written days have an order; a relative bound is compared with nothing."""
    comparable = not isinstance(low, str) or (low[0].isdigit() and high[0].isdigit())
    return (high, low) if comparable and high < low else (low, high)


def _range(fields: tuple[str, ...], bounds: st.SearchStrategy[Any]) -> st.SearchStrategy[dict[str, Any]]:
    both = st.tuples(bounds, bounds).map(lambda pair: dict(zip(("from", "to"), _in_order(*pair), strict=True)))
    ends = st.fixed_dictionaries({"from": bounds}) | st.fixed_dictionaries({"to": bounds}) | both
    return st.builds(lambda name, bound: {"field": name, **bound}, st.sampled_from(fields), ends)


_role = st.sampled_from(enums.PERSON_ROLES)
_leaf = st.one_of(
    st.sampled_from(enums.FIXED_FIELDS).flatmap(
        lambda name: st.fixed_dictionaries({"field": st.just(name), "in": _few(st.sampled_from(FIXED_VALUES[name]))})),
    st.fixed_dictionaries({"field": st.sampled_from(enums.FREE_FIELDS), "in": _few(_WORDS)}),
    _range(enums.CALENDAR_DATE_FIELDS, _days),
    _range(enums.MOMENT_FIELDS, _moments),
    _range(enums.NUMBER_FIELDS, _numbers),
    st.fixed_dictionaries({"field": st.sampled_from(FIELDS), "missing": st.booleans()}),
    st.fixed_dictionaries({"person": st.fixed_dictionaries({"role": _role, "is": st.just("me")})}),
    st.fixed_dictionaries({"person": st.fixed_dictionaries({"role": _role, "ids": _few(_KEYS)})}),
    st.fixed_dictionaries({"person": st.fixed_dictionaries({"role": _role, "missing": st.booleans()})}),
)


def _level(inner: st.SearchStrategy[Any]) -> st.SearchStrategy[dict[str, Any]]:
    group = st.lists(inner, min_size=1, max_size=2)
    return st.one_of(
        _leaf,
        st.fixed_dictionaries({"all_of": group}),
        st.fixed_dictionaries({"any_of": group}),
        st.fixed_dictionaries({"not": inner}),
    )


_container = st.fixed_dictionaries({"container": st.fixed_dictionaries({"ids": _few(_KEYS)})})
_parent = st.fixed_dictionaries({
    "parent": st.fixed_dictionaries({"ids": _few(_KEYS)}) | st.fixed_dictionaries({"missing": st.booleans()})})

queries: st.SearchStrategy[dict[str, Any]] = st.builds(
    lambda conditions, container, parent: {"where": [*conditions, *([container] if container else []), *([parent] if parent else [])]},
    st.lists(_level(_level(_leaf)), max_size=2),
    st.none() | _container,
    st.none() | _parent,
)

_sorts = st.sampled_from(["newest", "oldest"]) | st.builds(
    lambda name, way: f"{name} {way}", st.sampled_from((*enums.DATE_FIELDS, *enums.NUMBER_FIELDS)), st.sampled_from(["asc", "desc"]))


def _tile(kind: str, **parts: st.SearchStrategy[Any]) -> st.SearchStrategy[dict[str, Any]]:
    return st.fixed_dictionaries(
        {"type": st.just(kind), "title": st.just("A tile"), "width": st.sampled_from(enums.TILE_WIDTHS), **parts})


def _tiles(names: list[str]) -> st.SearchStrategy[dict[str, Any]]:
    query = st.sampled_from(names)
    measure = st.fixed_dictionaries({"op": st.sampled_from(enums.MEASURE_OPS), "field": st.sampled_from(enums.NUMBER_FIELDS)})
    return st.one_of(
        _tile("number", query=query),
        _tile("number", query=query, measure=measure),
        _tile("table", query=query, columns=st.lists(st.sampled_from(("title", *FIELDS)), min_size=1, max_size=8, unique=True),
              sort=_sorts, rows=st.integers(1, 50)),
        _tile("bar", query=query, group_by=st.fixed_dictionaries({"field": st.sampled_from(VALUE_FIELDS)})
              | st.fixed_dictionaries({"person_role": _role})),
        _tile("line", query=query, group_by=st.fixed_dictionaries({"month": st.sampled_from(enums.DATE_FIELDS)})),
        _tile("text", text=st.sampled_from(["Some text.", "Some text\nin\n\nthree lines."])),
    )


@st.composite
def definitions(draw: st.DrawFn) -> dict[str, Any]:
    """A stored definition: an id on every tile, and no query that no tile uses."""
    found = {f"q{i}": q for i, q in enumerate(draw(st.lists(queries, min_size=1, max_size=3)))}
    tiles = [
        *(draw(_tiles([name]).filter(lambda t: "query" in t)) for name in found),
        *draw(st.lists(_tiles(list(found)), max_size=6)),
    ]
    return {
        "schemaVersion": 1, "title": "A dashboard", "layout": "grid",
        "timezone": draw(st.sampled_from(["viewer", "Asia/Kathmandu"])),
        "weekStartsOn": draw(st.sampled_from(enums.WEEK_STARTS)),
        "refreshSeconds": draw(st.none() | st.integers(60, 3600)),
        "queries": found,
        "tiles": [{"id": f"t{i + 1}", **tile} for i, tile in enumerate(tiles)],
    }


# --- the rules for characters, written a second time and letter by letter ---------------------------------------------


def _between(code: int, *ranges: tuple[int, int]) -> bool:
    return any(low <= code <= high for low, high in ranges)


def refused_mark(code: int) -> bool:
    return _between(code, (0x00, 0x1F), (0x7F, 0x9F), (0x2028, 0x202E), (0x2066, 0x2069))


def is_space(code: int) -> bool:
    return code in (0x20, 0xA0, 0x1680, 0x202F, 0x205F, 0x3000, 0xFEFF) or _between(code, (0x2000, 0x200A), (0x2028, 0x2029))


def is_hidden(code: int) -> bool:
    return is_space(code) or code in (0xAD, 0x34F, 0x61C, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x3164, 0xFFA0) or _between(
        code, (0x180B, 0x180F), (0x200B, 0x200F), (0x2060, 0x2064), (0x206A, 0x206F), (0xFE00, 0xFE0F))
