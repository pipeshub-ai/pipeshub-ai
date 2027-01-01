"""One question to the record query for every tile it can answer, and words that say exactly what was asked."""

from __future__ import annotations

import datetime as dt
import itertools
import json
import re
import unicodedata
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.modules.dashboards.contract import (
    FREE_FIELDS,
    Definition,
    DefinitionRefused,
    QueryKey,
    check_draft,
    check_stored,
    query_keys,
    read_stored,
)
from app.modules.dashboards.describe import Names as DashboardNames
from app.modules.dashboards.describe import _names_of
from app.modules.dashboards.plan import (
    GROUPS,
    PageMarkRefused,
    TileNotRunnable,
    plan_runs,
    to_record_query,
    without_places,
)
from app.modules.dashboards.words import (
    A_PERSON,
    date_bound,
    named,
    query_words,
    render,
    request_anchor,
    tile_words,
)
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_fields import FIELDS, ROW_SECTIONS
from app.modules.retrieval.record_query.engine import resolve_people
from app.modules.retrieval.record_query.evaluate import (
    bounded_groups,
    evaluate_all,
    field_value,
)
from app.modules.retrieval.record_query.model import MAX_GROUPS, MAX_ROWS, RecordQuery
from app.modules.retrieval.record_query.paging import encode_cursor, page
from tests.unit.modules.dashboards.support import (
    HOSTILE,
    KEYS,
    SPOOF,
    definitions,
    is_hidden,
    queries,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

DASHBOARDS = Path(__file__).resolve().parents[6] / "contracts" / "dashboards"
EXAMPLE = json.loads((DASHBOARDS / "vectors" / "stored" / "v1.json").read_text(encoding="utf-8"))
ANCHOR = request_anchor(int(dt.datetime(2026, 12, 23, 9, 30, tzinfo=dt.UTC).timestamp() * 1000), "Europe/Berlin")
MANY = settings(max_examples=250, deadline=None, derandomize=True, database=None, suppress_health_check=[HealthCheck.too_slow])


def _ids(definition: Definition) -> list[str]:
    return [tile["id"] for tile in definition.data["tiles"]]


def _wire(query: RecordQuery) -> dict[str, Any]:
    return query.model_dump(by_alias=True, exclude_none=True)


# --- the plan ---------------------------------------------------------------------------------------------------------


def test_a_number_and_a_table_on_one_query_are_one_run() -> None:
    definition = check_stored(EXAMPLE)
    runs = plan_runs(definition, ["t1", "t2"])
    assert [(run.query, run.tiles) for run in runs] == [("overdue", ("t1", "t2"))]

    asked = to_record_query(definition, runs[0], ANCHOR)

    assert (asked.aggregate.op, asked.group_by, asked.limit, asked.sort, asked.cursor) == ("count", None, 25, "due asc", None)


def test_a_sum_joins_the_count_and_a_second_grouping_is_a_second_run() -> None:
    runs = plan_runs(check_stored(EXAMPLE), ["t1", "t2", "t3", "t5", "t6", "t7", "t12"])
    assert [(run.query, run.tiles) for run in runs] == [
        ("overdue", ("t1", "t2", "t3")), ("constructor", ("t5",)), ("constructor", ("t6",)), ("constructor", ("t7",)),
    ]


def test_only_what_was_asked_for_runs() -> None:
    definition = check_stored(EXAMPLE)
    assert [run.tiles for run in plan_runs(definition, ["t7", "t7"])] == [("t7",)]
    assert plan_runs(definition, ["t12"]) == ()
    assert plan_runs(definition, []) == ()


def test_a_draft_tile_is_named_by_its_place() -> None:
    draft = {**EXAMPLE, "tiles": [{k: v for k, v in tile.items() if k != "id"} for tile in EXAMPLE["tiles"]]}
    assert [run.tiles for run in plan_runs(check_draft(draft), [0, 1])] == [(0, 1)]


def test_a_tile_this_version_cannot_answer_never_runs() -> None:
    raw = json.loads(json.dumps(EXAMPLE))
    raw["tiles"][0]["colour"] = "red"
    definition = read_stored(raw)
    assert [run.tiles for run in plan_runs(definition, ["t2"])] == [("t2",)]
    for tile in ("t1", "t99", 0):
        with pytest.raises(TileNotRunnable):
            plan_runs(definition, [tile])
        with pytest.raises(TileNotRunnable):
            tile_words(definition, tile)


def test_a_tile_of_a_later_type_or_on_a_later_query_has_no_run_and_no_words() -> None:
    table = {**EXAMPLE["tiles"][1], "query": "later"}
    raw = {**EXAMPLE, "queries": {**EXAMPLE["queries"], "later": {"where": [{"sounds_like": "x"}]}}, "tiles": [*EXAMPLE["tiles"][:9], {**table, "id": "t20"}, {"id": "t21", "type": "map"}, {"id": "t22"}]}
    definition = read_stored(raw)
    assert set(definition.unsupported) == {"t20", "t21", "t22"}
    for tile in definition.unsupported:
        for ask in (lambda t: plan_runs(definition, [t]), lambda t: tile_words(definition, t), lambda t: plan_runs(definition, [t], {t: _mark("due asc", 5)})):
            with pytest.raises(TileNotRunnable):
                ask(tile)


@MANY
@given(raw=definitions(), data=st.data())
def test_every_tile_asked_for_is_in_one_run_and_no_run_could_be_saved(raw: dict[str, Any], data: st.DataObject) -> None:
    definition = check_stored(raw)
    tiles = {tile["id"]: tile for tile in raw["tiles"]}
    asked = data.draw(st.lists(st.sampled_from(sorted(tiles)), unique=True))
    runs = plan_runs(definition, asked)

    assert sorted(t for run in runs for t in run.tiles) == sorted(t for t in asked if tiles[t]["type"] != "text")
    for name in raw["queries"]:
        on_it = [tiles[t] for t in asked if tiles[t].get("query") == name]
        # One run answers one sum, one grouping and one table; the most different ones of a kind is what cannot be shared.
        kinds = [
            {json.dumps(tile["measure"]) for tile in on_it if "measure" in tile},
            {json.dumps(tile["group_by"]) for tile in on_it if "group_by" in tile},
            {(tile["sort"], tile["rows"]) for tile in on_it if tile["type"] == "table"},
        ]
        assert sum(run.query == name for run in runs) == (max(1, *map(len, kinds)) if on_it else 0)
    for run in runs:
        query = to_record_query(definition, run, ANCHOR)
        for tile in (tiles[str(t)] for t in run.tiles):
            assert tile["query"] == run.query
            if tile["type"] == "table":
                assert (query.sort, query.limit) == (tile["sort"], tile["rows"])
            elif "group_by" in tile:
                assert query.group_by is not None
                assert query.group_by.model_dump(exclude_none=True, exclude_defaults=True) == tile["group_by"]
                assert query.top == GROUPS
            elif "measure" in tile:
                assert query.aggregate.model_dump() == tile["measure"]
        assert query.limit <= MAX_ROWS and query.top <= MAX_GROUPS
        if not any(tiles[str(t)]["type"] == "table" for t in run.tiles):
            assert query.limit == 0


def _mark(sort: str, value: int) -> str:
    return encode_cursor(sort, (0, value, 0, "r-1"))


def test_a_page_mark_moves_only_the_table_it_is_for() -> None:
    definition = check_stored(EXAMPLE)
    mark = _mark("due asc", 5)
    runs = plan_runs(definition, ["t1", "t2"], {"t2": mark})
    assert [run.tiles for run in runs] == [("t1", "t2")]
    assert to_record_query(definition, runs[0], ANCHOR).cursor == mark


@pytest.mark.parametrize(
    "marks",
    [{"t1": _mark("due asc", 5)}, {"t5": "x"}, {"t2": "Zanzibar-7731"}, {"t2": ""}, {"t2": _mark("due desc", 5)}, {"t99": _mark("due asc", 5)}],
    ids=["a number tile", "a tile not asked for", "not a mark", "an empty mark", "a mark of another sort", "no such tile"],
)
def test_a_page_mark_that_is_not_this_tables_is_refused(marks: dict[str, str]) -> None:
    with pytest.raises(PageMarkRefused) as refused:
        plan_runs(check_stored(EXAMPLE), ["t1", "t2"], marks)
    assert "Zanzibar" not in f"{refused.value!s}{refused.value!r}"
    assert refused.value.__cause__ is None and (refused.value.__context__ is None or refused.value.__suppress_context__)


# --- the query asked --------------------------------------------------------------------------------------------------


def test_the_words_of_the_contract_reach_the_record_query_in_its_own_form() -> None:
    definition = check_stored(EXAMPLE)
    asked = {run.query: to_record_query(definition, run, ANCHOR) for run in plan_runs(definition, _ids(definition))}

    assert _wire(asked["overdue"])["where"] == [
        {"field": "record_type", "in": ["TICKET"]},
        {"person": {"role": "assignee", "name": "me"}},
        {"field": "priority", "in": ["HIGH", "HIGHEST", "CRITICAL", "BLOCKER"]},
        {"field": "due", "to": "today-1d"},
        {"field": "state_category", "in": ["not_started", "in_progress", "open"]},
    ]
    where = _wire(asked["constructor"])["where"]
    assert where[0] == {"field": "container", "in": ["c-1", "c-2"]}
    assert where[1] == {"field": "parent", "in": ["r-1"]}
    assert where[2] == {"person": {"role": "reporter", "ids": ["p-1", "p-2"]}}
    assert {"field": "updated", "from": "today-2d", "to": "now+2h"} in where  # Wednesday; the week starts on Monday


def test_every_date_of_a_run_is_read_at_the_one_clock_it_was_given(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_clock() -> int:
        raise AssertionError("the wall clock was read")

    monkeypatch.setattr("app.modules.retrieval.record_query.relative_time.now_ms", no_clock)
    definition = check_stored(EXAMPLE)
    for run in plan_runs(definition, _ids(definition)):
        for condition in to_record_query(definition, run, ANCHOR).where:
            if getattr(condition, "relative", False):
                assert condition.bounds_ms() != (None, None)


# --- the words --------------------------------------------------------------------------------------------------------

_SEPARATE = {"and": " and ", "or": " or "}
_DAYS = {"monday": ("Monday", "Sunday"), "sunday": ("Sunday", "Saturday"), "saturday": ("Saturday", "Friday")}


HIDDEN = "something you can't open"
NAMELESS = "something without a name"
OPEN, CLOSE = "“" + chr(0x2068), chr(0x2069) + "”"


def _shown(text: str) -> str:
    """A value or a name as a sentence may show it, written a second time: the rule and not the code."""
    kept = "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Zl", "Zp") and not 0x202A <= ord(c) <= 0x202E and not 0x2066 <= ord(c) <= 0x2069)
    kept = kept if len(kept) <= 200 else kept[:200] + "…"
    return kept.replace("“", "‘").replace("”", "’")


class _Reader:
    """Reads a sentence back from its text alone, as a person reads it: what stands between the quote marks is somebody
    else's, all the rest is ours, and what it finds must be what the record query was asked."""

    def __init__(self, text: str, week: str) -> None:
        self._named: list[str] = []
        self._week = week

        def taken(found: re.Match[str]) -> str:
            self._named.append(found[1])
            return f"\x01{len(self._named) - 1}\x02"

        self.text = re.sub(f"{OPEN}(.*?){CLOSE}", taken, text, flags=re.DOTALL)
        assert not set(self.text) & {"“", "”", chr(0x2068), chr(0x2069), "\n"}, "words of somebody else's among ours"

    def where(self, text: str) -> list[dict[str, Any]]:
        if text == "every record you can open":
            return []
        return [self.condition(part) for part in self._split(text.removeprefix("records where "), "and")]

    @staticmethod
    def _split(text: str, by: str) -> list[str]:
        parts, depth, start, at = [], 0, 0, 0
        while at < len(text):
            depth += (text[at] == "(") - (text[at] == ")")
            if depth == 0 and text.startswith(_SEPARATE[by], at):
                parts.append(text[start:at])
                at = start = at + len(_SEPARATE[by])
                continue
            at += 1
        return [*parts, text[start:]]

    def _things(self, text: str) -> list[str | None]:
        parts = text.removeprefix("one of ").split(", ")
        assert (len(parts) > 1) == text.startswith("one of ")
        assert all(part in (HIDDEN, NAMELESS) or re.fullmatch("\x01\\d+\x02", part) for part in parts), text
        return [None if part == HIDDEN else "" if part == NAMELESS else self._named[int(part[1:-1])] for part in parts]

    def _bound(self, text: str, field: str) -> str | float:
        if FIELDS[field].kind.value == "number":
            return json.loads(text)
        first, last = _DAYS[self._week]
        calendar = {
            f"the first day of this week ({first})": "start_of_week", f"the last day of this week ({last})": "end_of_week",
            "the first day of this month": "start_of_month", "the last day of this month": "end_of_month",
        }
        if text in calendar:
            return date_bound(calendar[text], ANCHOR, self._week)
        if moved := re.fullmatch(r"(\d+) (hour|day|week)s? (before|after) (now|today)", text):
            n, unit, way, base = moved.groups()
            return f"{base}{'-' if way == 'before' else '+'}{n}{unit[0]}"
        if not FIELDS[field].calendar_dates and text not in ("now", "today"):
            assert text.endswith(" (UTC)")
        return text.removesuffix(" (UTC)")

    def condition(self, text: str) -> dict[str, Any]:
        if text.startswith("not (") and text.endswith(")"):
            return {"not": self.condition(text[5:-1])}
        for start, group in (("(all of: ", "all_of"), ("(any of: ", "any_of")):
            if text.startswith(start) and text.endswith(")"):
                return {group: [self.condition(text[len(start):-1])]}
        if text.startswith("(") and text.endswith(")"):
            ands, ors = self._split(text[1:-1], "and"), self._split(text[1:-1], "or")
            assert (len(ands) > 1) != (len(ors) > 1), "a group mixes and with or, or holds one condition and does not say how"
            if len(ors) > 1:
                return {"any_of": [self.condition(p) for p in ors]}
            return {"all_of": [self.condition(p) for p in ands]}
        for start, name in (("it is inside ", "container"), ("it is directly under ", "parent")):
            if text.startswith(start):
                return {"field": name, "in": self._things(text.removeprefix(start))}
        if text in ("it has no parent you can open", "it has a parent you can open"):
            return {"field": "parent", "missing": " no " in text}
        if text.startswith(("nobody is ", "somebody is ")):
            who, _, role = text.partition(" is ")
            return {"person": {"role": role.replace(" ", "_"), "missing": who == "nobody"}}
        label, _, rest = text.partition(" is ")
        name = label.replace(" ", "_")
        if rest == "you":
            return {"person": {"role": name, "name": "me"}}
        if rest in ("empty", "filled in"):
            return {"field": name, "missing": rest == "empty"}
        if name not in FIELDS:
            return {"person": {"role": name, "ids": self._things(rest)}}
        if FIELDS[name].kind.value in ("value", "text"):
            if "\x01" in rest:
                assert rest.endswith(" (capital letters ignored)")
                return {"field": name, "in": self._things(rest.removesuffix(" (capital letters ignored)"))}
            values = rest.removeprefix("one of ").split(", ")
            assert (len(values) > 1) == rest.startswith("one of ")
            return {"field": name, "in": values}
        if both := re.fullmatch(r"from (.*) through (.*)", rest):
            return {"field": name, "from": self._bound(both[1], name), "to": self._bound(both[2], name)}
        dated = FIELDS[name].kind.value == "date"
        ends = {"no earlier than ": "from", "no later than ": "to"} if dated else {"at least ": "from", "at most ": "to"}
        (said,) = (words for words in ends if rest.startswith(words))
        return {"field": name, ends[said]: self._bound(rest.removeprefix(said), name)}


Names = dict[str, str | None]
_names: st.SearchStrategy[Names] = st.fixed_dictionaries({key: st.one_of(
    st.none(), st.sampled_from(HOSTILE), st.lists(st.sampled_from(HOSTILE) | st.text(max_size=3), max_size=4).map("".join),
    st.sampled_from(["a" * 201, "a\nb", chr(0x202E) + "a" + chr(0x2069), chr(0x2028)])) for key in KEYS})


def _name_of(names: Names) -> Callable[[QueryKey], str | None]:
    return lambda key: names[key.id]


def _as_shown(where: object, names: Names) -> object:
    """What was asked, each author's word and each key as the sentence may show it."""
    if isinstance(where, list):
        return [_as_shown(condition, names) for condition in where]
    if not isinstance(where, dict):
        return where
    if where.get("field") in ("container", "parent") and "in" in where:
        return {**where, "in": [_shown_name(names[key]) for key in where["in"]]}
    if where.get("field") in FREE_FIELDS and "in" in where:
        return {**where, "in": [_shown(value) for value in where["in"]]}
    if "ids" in where:
        return {**where, "ids": [_shown_name(names[key]) for key in where["ids"]]}
    return {name: _as_shown(part, names) for name, part in where.items()}


def _shown_name(name: str | None) -> str | None:
    """None for a thing the reader may not open, and nothing for a name nobody would see anything of."""
    if name is None:
        return None
    shown = _shown(name)
    return "" if all(is_hidden(ord(c)) for c in shown[:200]) else shown


def _definition(query: dict[str, Any], tile: dict[str, Any], week: str = "monday") -> Definition:
    return check_stored({**EXAMPLE, "weekStartsOn": week, "queries": {"q": query}, "tiles": [
        {"id": "t1", "title": "T", "width": "half", "query": "q", **tile}]})


@MANY
@given(query=queries, week=st.sampled_from(["monday", "sunday", "saturday"]), names=_names)
def test_the_words_of_a_query_say_what_the_record_query_is_asked(query: dict[str, Any], week: str, names: Names) -> None:
    definition = _definition(query, {"type": "number"}, week)
    asked = to_record_query(definition, plan_runs(definition, ["t1"])[0], ANCHOR)

    said = _Reader(render(query_words(definition.data["queries"]["q"], week), _name_of(names)), week)

    assert said.where(said.text) == _as_shown(_wire(asked)["where"], names)


# Of somebody outside the organisation: their address as a source sends it for a name, alone, in other words or cut in two.
_ADDRESSES = ("ada@out.example", "Bo.B+x@Sub.Out.Example")
_outsiders = st.builds(
    lambda around, address, at, cut, sign, email: {
        "name": f"{around[0]}{address[:at]}{cut}{address[at:]}{around[1]}".replace("@", sign), "email": email and address},
    st.tuples(*[st.sampled_from(["", " ", "<", ">", "(", *HOSTILE]) | st.text(max_size=3)] * 2), st.sampled_from(_ADDRESSES), st.integers(0, 15),
    st.sampled_from(["", " ", "\n", "\t", "\x85", *map(chr, (0xA0, 0x200A, 0x200B, 0x2028, 0x202E, 0x2069, 0x3000, 0x3164))]),
    st.sampled_from(["@", "\uff20", "\ufe6b", "%40", " (at) "]), st.booleans())


@MANY
@given(query=queries, week=st.sampled_from(["monday", "sunday"]), sent=st.fixed_dictionaries(dict.fromkeys(KEYS, _outsiders)))
def test_no_sentence_shows_the_address_of_somebody_outside_the_organisation(
    query: dict[str, Any], week: str, sent: dict[str, dict[str, Any]],
) -> None:
    """Named as a dashboard names them, from what the stores give for a person. Every other word is as it was."""
    words = query_words(_definition(query, {"type": "number"}, week).data["queries"]["q"], week)
    nodes = [{"id": key, "collection": "person", "name": person["name"], "email": person["email"] or None} for key, person in sent.items()]
    called = _names_of(nodes, [{"id": key} for key in sent], frozenset(KEYS), SimpleNamespace(found=()))
    keys = {QueryKey(word.kind, word.text) for word in words if word.kind in ("person", "container", "parent")}
    of = {key: called[key.id] if key.kind == "person" else "A place" for key in keys}

    said = DashboardNames(of, frozenset()).words(words)

    assert len(said) == len(words)
    for was, word in zip(words, said, strict=True):
        if was.kind == "person":
            assert word == A_PERSON
    told = "".join(word.text for was, word in zip(words, said, strict=True) if was.kind != "value").casefold()
    assert not [address for address in _ADDRESSES if address.casefold() in told]


def _differing() -> Iterator[dict[str, Any]]:
    """Conditions that differ from one another in one thing each."""
    free: list[list[str]] = [*([word.strip()] for word in HOSTILE), ["bug", "or"], ["or", "bug"], ["bug, or"], ["bug”, “or"], ["bug", "or", "7"]]
    for name in ("labels", "release"):
        yield from ({"field": name, "in": values} for values in free)
    for name in FIELDS:
        if name in (*FREE_FIELDS, "status", "due", "created", "points"):
            yield from ({"field": name, "missing": missing} for missing in (True, False))
    yield from ({"field": "status", "in": values} for values in (["OPEN"], ["NEW"], ["OPEN", "NEW"], ["NEW", "OPEN"]))
    days = ["today", "today-1d", "today+1d", "today-10d", "today-7d", "today-1w", "today+1w", "2026-12-01", "start_of_week", "end_of_week", "start_of_month", "end_of_month"]
    for name, bounds in (("due", days), ("created", [*days, "now", "now-1h", "now-10h", "now-24h", "now-1d", "now+1d"]), ("points", [0, 1, -1, 0.5, 1e-7, 1e15])):
        yield from ({"field": name, side: bound} for bound in bounds for side in ("from", "to"))
        yield from ({"field": name, "from": low, "to": high} for low in bounds[:4] for high in bounds[:4] if name != "points" or low <= high)
    for role in ("assignee", "owner"):
        yield from ({"person": {"role": role, **said}} for said in (
            {"is": "me"}, {"missing": True}, {"missing": False}, {"ids": ["k-1"]}, {"ids": ["k-2"]}, {"ids": ["k-1", "k-2"]}, {"ids": ["you"]}))


def test_two_queries_share_a_sentence_only_when_they_ask_the_same() -> None:
    names: Names = {"k-1": "“x”", "k-2": "x", "k-3": "y”, “x", "you": "you", "TICKET": None}
    one = list(_differing())
    some = [one[0], {"field": "labels", "in": [SPOOF]}, {"person": {"role": "assignee", "is": "me"}}, {"field": "labels", "in": ["urgent"]}]
    groups = [{kind: list(picked)} for kind in ("all_of", "any_of") for n in (1, 2, 3) for picked in itertools.product(some, repeat=n)]
    found: dict[str, list[object]] = defaultdict(list)
    alone = [{kind: {"ids": ids}} for kind in ("container", "parent") for ids in (["k-1"], ["k-2"], ["k-3"], ["k-1", "k-2"], ["you"], ["TICKET"])]
    wheres = [[], *([c] for c in (*one, *groups, *alone)), *([{"not": c}] for c in (*one, *groups)), *(list(p) for n in (2, 3) for p in itertools.product(some, repeat=n)),
              [{"parent": {"missing": True}}], [{"parent": {"missing": False}}]]
    for where in wheres:
        definition = _definition({"where": where}, {"type": "number"})
        same = _as_shown(_wire(to_record_query(definition, plan_runs(definition, ["t1"])[0], ANCHOR))["where"], names)
        text = render(tile_words(definition, "t1"), _name_of(names))
        if same not in found[text]:
            found[text].append(same)
    assert len(found) > 600
    assert [text for text, asked in found.items() if len(asked) > 1] == []


def test_a_word_of_the_author_cannot_be_read_as_ours() -> None:
    honest = [{"field": "labels", "in": ["bug"]}, {"person": {"role": "assignee", "is": "me"}}, {"field": "labels", "in": ["urgent"]}]
    true = render(query_words({"where": honest}, "monday"), lambda _: None)
    for said in (
        render(query_words({"where": [{"field": "labels", "in": [SPOOF]}]}, "monday"), lambda _: None),
        render(query_words({"where": [{"container": {"ids": ["c"]}}]}, "monday"), lambda _: "Payments and assignee is you"),
        render(query_words({"where": [{"container": {"ids": ["c"]}}]}, "monday"), lambda _: SPOOF),
    ):
        assert said != true
        ours = re.sub(f"{OPEN}.*?{CLOSE}", "", said)
        assert "assignee" not in ours and "you" not in ours


def test_a_name_is_shown_without_what_a_value_may_not_hold_and_cut() -> None:
    query = {"where": [{"container": {"ids": ["c"]}}]}

    def said(name: str | None) -> str:
        return render(query_words(query, "monday"), lambda _: name).removeprefix("records where it is inside ")

    refused = [*range(0x20), *range(0x7F, 0xA0), *range(0x202A, 0x202F), *range(0x2066, 0x206A), 0x2028, 0x2029]
    assert said("a" + "".join(map(chr, refused)) + "b") == f"{OPEN}ab{CLOSE}"
    assert said("a" * 200) == f"{OPEN}{'a' * 200}{CLOSE}"
    assert said("a" * 201) == f"{OPEN}{'a' * 200}…{CLOSE}"
    assert said("The “best” team") == f"{OPEN}The ‘best’ team{CLOSE}"
    assert said(None) == HIDDEN
    assert said(HIDDEN) == f"{OPEN}{HIDDEN}{CLOSE}"


@pytest.mark.parametrize("name", ["", " ", "\n\r", chr(0x200B), chr(0xAD) + " ", chr(0x3164), chr(0x202E), chr(0xFEFF), chr(0x200B) * 200 + "x"])
def test_a_name_that_shows_nothing_is_said_in_our_words(name: str) -> None:
    (_, said) = named(query_words({"where": [{"container": {"ids": ["c"]}}]}, "monday"), lambda _: name)[-2:]
    assert (said.kind, said.text) == ("plain", "something without a name")


def test_the_parts_of_a_sentence_keep_our_words_values_and_names_apart_and_hold_no_key() -> None:
    query = {"where": [
        {"field": "labels", "in": ["bug"]}, {"person": {"role": "owner", "ids": ["k-1"]}},
        {"container": {"ids": ["k-2"]}}, {"parent": {"ids": ["k-3", "k-hidden"]}}]}
    names = {"k-1": "Ana\n“A”", "k-2": "Payments", "k-3": "Checkout"}

    parts = named(query_words(query, "monday"), lambda key: names.get(key.id))

    assert [(part.kind, part.text) for part in parts if part.kind != "plain"] == [
        ("value", "bug"), ("person", "Ana“A”"), ("container", "Payments"), ("parent", "Checkout")]
    assert HIDDEN in "".join(part.text for part in parts if part.kind == "plain")
    assert "k-" not in "".join(part.text for part in parts)


def test_a_written_day_says_whose_day_it_is() -> None:
    def said(field: str) -> str:
        return render(query_words({"where": [{"field": field, "to": "2026-12-01"}]}, "monday"), lambda _: None)

    assert said("created") == "records where created is no later than 2026-12-01 (UTC)"
    assert said("due") == "records where due is no later than 2026-12-01"


def test_tables_that_differ_only_in_their_rows_are_two_runs() -> None:
    table = {"type": "table", "title": "T", "width": "half", "query": "q", "columns": ["title"], "sort": "due asc"}
    definition = check_stored({**EXAMPLE, "queries": {"q": {"where": []}}, "tiles": [
        {**table, "id": "t1", "rows": 5}, {**table, "id": "t2", "rows": 6}, {**table, "id": "t3", "rows": 5}]})
    assert [run.tiles for run in plan_runs(definition, ["t1", "t2", "t3"])] == [("t1", "t3"), ("t2",)]


@MANY
@given(raw=definitions(), names=_names)
def test_the_words_of_a_tile_say_how_its_run_is_read(raw: dict[str, Any], names: Names) -> None:
    definition = check_stored(raw)
    week = raw["weekStartsOn"]
    for tile in raw["tiles"]:
        words = tile_words(definition, tile["id"])
        if tile["type"] == "text":
            assert words == ()
            continue
        (run,) = plan_runs(definition, [tile["id"]])
        asked = to_record_query(definition, run, ANCHOR)
        inner = render(query_words(raw["queries"][tile["query"]], week), _name_of(names))
        text = render(words, _name_of(names))
        before, _, after = text.partition(inner)
        ops = {"sum": "The sum of", "min": "The smallest", "max": "The largest", "avg": "The average"}
        if tile["type"] == "table":
            assert before == "A list of "
            name, _, way = asked.sort.partition(" ")
            order = f"{name} first" if not way else (
                f"by {name.replace('_', ' ')}, "
                + ({"asc": "earliest", "desc": "latest"} if FIELDS[name].kind.value == "date" else {"asc": "lowest", "desc": "highest"})[way] + " first")
            assert after == f"; columns: {', '.join(c.replace('_', ' ') for c in tile['columns'])}; {order}; {asked.limit} a page"
        elif asked.group_by is None:
            op, field = asked.aggregate.op, asked.aggregate.field
            assert before == ("The number of " if op == "count" else f"{ops[op]} {str(field).replace('_', ' ')} of ")
            assert after == ""
        else:
            by = asked.group_by
            assert before == "The number of "
            if by.month:
                assert after == f", for each month of {by.month.replace('_', ' ')} (UTC); at most {asked.top} months in a row, the latest"
            else:
                several = by.person_role or FIELDS[str(by.field)].multi
                assert after == (
                    f", for each {(by.field or by.person_role or '').replace('_', ' ')}; at most the {asked.top} with the most records"
                    + ("; a record with several is counted under each" if several else ""))


def test_a_sentence_as_a_person_reads_it() -> None:
    definition = check_stored(EXAMPLE)
    names = {"p-1": "Alice", "c-1": "Payments", "r-1": "Checkout"}

    def name_of(key: QueryKey) -> str | None:
        return names.get(key.id)

    assert render(tile_words(definition, "t3"), name_of) == (
        "The sum of points of records where record type is TICKET and assignee is you"
        " and priority is one of HIGH, HIGHEST, CRITICAL, BLOCKER and due is no later than 1 day before today"
        " and state category is one of not_started, in_progress, open"
    )
    said = render(tile_words(definition, "t5"), name_of)
    assert f"it is inside one of {OPEN}Payments{CLOSE}, something you can't open and it is directly under {OPEN}Checkout{CLOSE}" in said
    assert f"labels is one of {OPEN}bug{CLOSE}, {OPEN}Störung{CLOSE} (capital letters ignored)" in said
    assert "c-2" not in said and "p-2" not in said
    assert render(tile_words(definition, "t7"), name_of).endswith(", for each month of created (UTC); at most 20 months in a row, the latest")


def _asked_and_said(tile: dict[str, Any], where: list[dict[str, Any]] | None = None) -> tuple[RecordQuery, str]:
    definition = check_stored({**EXAMPLE, "queries": {"q": {"where": where or []}}, "tiles": [
        {"id": "t1", "title": "T", "width": "half", "query": "q", **tile}]})
    (run,) = plan_runs(definition, ["t1"])
    return to_record_query(definition, run, ANCHOR), render(tile_words(definition, "t1"), lambda _: None)


def _row(key: str, **values: object) -> dict[str, Any]:
    """A record as the record query reads it, each value where the field registry says a row holds it."""
    row: dict[str, Any] = {"_key": key, "recordType": "TICKET", "sortTs": 0}
    for name, value in values.items():
        spec = FIELDS[name]
        part = row.setdefault(ROW_SECTIONS[spec.store], {}) if spec.store in ROW_SECTIONS else row
        part[spec.row_name] = value
    return row


def _ms(year: int, month: int, day: int = 15) -> int:
    return int(dt.datetime(year, month, day, tzinfo=dt.UTC).timestamp() * 1000)


# Which months are quiet: the last ones, and some in between, where neither the first nor the last months are the busy ones.
@pytest.mark.parametrize("quiet", [(20, 21, 22, 23), (0, 7, 13, 23)])
def test_a_line_shows_the_months_its_sentence_promises(quiet: tuple[int, ...]) -> None:
    asked, said = _asked_and_said({"type": "line", "group_by": {"month": "created"}})
    months = [(2024 + n // 12, n % 12 + 1) for n in range(GROUPS + len(quiet))]
    rows = [_row(f"{y}-{m}-{i}", created=_ms(y, m)) for n, (y, m) in enumerate(months) for i in range(1 if n in quiet else 2)]
    names = [f"{y}-{m:02d}" for y, m in months]
    promised = names[-GROUPS:] if "latest" in said else [name for n, name in enumerate(names) if n not in quiet]
    kept = bounded_groups(asked, rows).shown
    assert sorted(g.key for g in kept) == promised, said


def test_a_place_that_is_not_shown_leaves_the_question_as_if_it_did_not_exist() -> None:
    seen, hidden = {"container": {"ids": ["seen"]}}, {"container": {"ids": ["hidden"]}}
    both, under = {"container": {"ids": ["seen", "hidden"]}}, {"parent": {"ids": ["hidden", "seen"]}}
    urgent = {"field": "priority", "in": ["HIGH"]}

    def left(*where: dict[str, Any]) -> list[dict[str, Any]] | None:
        return without_places(where, lambda key: key.id == "seen")

    assert left(urgent, both, under) == [urgent, seen, {"parent": {"ids": ["seen"]}}]
    assert left(urgent, hidden) is None
    assert left({"any_of": [hidden, urgent]}) == [{"any_of": [urgent]}]
    assert left({"any_of": [hidden, hidden]}) is None
    assert left(urgent, {"all_of": [hidden, urgent]}) is None
    # Not in something that does not exist: every record is.
    assert left(urgent, {"not": hidden}) == [urgent]
    assert left({"not": hidden}) == []
    assert left({"any_of": [{"not": hidden}, urgent]}) == []
    assert left({"not": {"any_of": [hidden, seen]}}) == [{"not": {"any_of": [seen]}}]
    assert left({"parent": {"missing": True}}, {"person": {"role": "assignee", "ids": ["hidden"]}}) == [
        {"parent": {"missing": True}}, {"person": {"role": "assignee", "ids": ["hidden"]}}]


async def test_no_key_of_a_person_means_whoever_looks() -> None:
    """The record query reads some ids as the person asking. A definition that held one would count somebody else for each
    reader, under a sentence that names one person."""
    # One letter of "me" replaced by every other character, every character alone, and a few besides.
    letters = [chr(code) for code in range(0x10000) if not 0xD800 <= code <= 0xDFFF]
    keys = [*letters, *(f"m{c}" for c in letters), *(f"{c}e" for c in letters), "ME", "ME ", " Me", "myself", "k-1"]

    def taken(ids: list[str]) -> bool:
        try:
            _asked_and_said({"type": "number"}, [{"person": {"role": "assignee", "ids": ids}}])
        except DefinitionRefused:
            return False
        return True

    query = RecordQuery.model_validate({"where": [{"person": {"role": "assignee", "ids": keys}}]})
    graph = SimpleNamespace(get_person_nodes=AsyncMock(return_value=[]))
    context = EntityAccessContext(
        org_id="o", user_key="whoever looks", app_level_app_ids=frozenset(), record_level_app_ids=frozenset(),
        record_group_ids=frozenset(), app_names={})
    resolved = await resolve_people(graph, context, query)
    kept = set(resolved.where[0].person.ids)
    means_the_reader = {key for key in keys if key not in kept}
    assert means_the_reader >= {"me", "Me", "mE", "ME"}
    assert sorted(filter(lambda key: taken([key]), means_the_reader)) == []
    assert all(taken([key]) for key in ("myself", "k-1", "m", "mé"))


def test_a_bar_shows_the_groups_its_sentence_promises() -> None:
    asked, said = _asked_and_said({"type": "bar", "group_by": {"field": "labels"}})
    assert said.endswith(f"; at most the {GROUPS} with the most records; a record with several is counted under each")
    labels = [f"label-{n:02d}" for n in range(GROUPS + 4)]
    # Record i carries every label from the i-th on, so the last label has the most records.
    kept = bounded_groups(asked, [_row(f"r{i}", labels=labels[i:]) for i in range(len(labels))]).shown
    assert [(g.key, g.count) for g in kept] == [(labels[n], n + 1) for n in reversed(range(4, len(labels)))]


@pytest.mark.parametrize(("sort", "words", "order"), [
    ("due asc", "by due, earliest first", ["low", "high", "none"]),
    ("due desc", "by due, latest first", ["high", "low", "none"]),
    ("points asc", "by points, lowest first", ["low", "high", "none"]),
    ("points desc", "by points, highest first", ["high", "low", "none"]),
    ("newest", "newest first", ["none", "high", "low"]),
    ("oldest", "oldest first", ["low", "high", "none"]),
])
def test_a_table_is_in_the_order_its_sentence_promises(sort: str, words: str, order: list[str]) -> None:
    asked, said = _asked_and_said({"type": "table", "columns": ["title"], "sort": sort, "rows": 5})
    assert said.endswith(f"; {words}; 5 a page")
    rows = [
        {**_row("high", due=_ms(2026, 5), points=8), "sortTs": 2},
        {**_row("none"), "sortTs": 3},
        {**_row("low", due=_ms(2026, 4), points=1), "sortTs": 1},
    ]
    shown, *_ = page(rows, sort=asked.sort, cursor=asked.cursor, limit=asked.limit, value_of=field_value)
    assert [row["_key"] for row in shown] == order


@pytest.mark.parametrize("name", sorted(FREE_FIELDS))
def test_capital_letters_are_ignored_where_the_sentence_says_so(name: str) -> None:
    asked, said = _asked_and_said({"type": "number"}, [{"field": name, "in": ["Störung"]}])
    assert said.endswith("(capital letters ignored)")
    for stored, matches in (("STÖRUNG", True), ("störung", True), ("Storung", False)):
        value = [stored] if FIELDS[name].multi else stored
        assert evaluate_all(asked.where, _row("r1", **{name: value})).value is matches


def test_an_authors_word_and_a_key_are_never_part_of_the_servers_own_words() -> None:
    for name, query in EXAMPLE["queries"].items():
        words = query_words(query, "monday")
        own = "".join(w.text for w in words if w.kind == "plain")
        assert not any(k.id in own for k in query_keys(query)), name
        assert "Störung" not in own
        assert [(w.kind, w.text) for w in words if w.kind not in ("plain", "value")] == [(k.kind, k.id) for k in query_keys(query)]
