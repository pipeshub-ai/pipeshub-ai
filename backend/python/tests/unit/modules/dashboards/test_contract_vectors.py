"""The dashboard definition: every shared vector, read as the Node reader reads it (contract-vectors.test.ts)."""

from __future__ import annotations

import contextlib
import copy
import json
import random
import unicodedata
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from hypothesis_jsonschema import from_schema
from pydantic import ValidationError

from app.modules.dashboards.contract import (
    HIDDEN,
    SCHEMA_VERSION,
    DefinitionRefused,
    Refusal,
    TileNotRunnable,
    check_draft,
    check_stored,
    query_keys,
    read_stored,
)
from app.modules.dashboards.generated.query import Query
from app.modules.dashboards.generated.tile import Tile
from app.modules.retrieval.record_fields import canonical_field, canonical_record_type
from harness_core.contracts import canonical_json, validate_contract
from tests.support.cpu_budget import thread_cpu
from tests.unit.contracts_harness.support import bundle, instance_schemas
from tests.unit.modules.dashboards.support import (
    definitions,
    is_hidden,
    is_space,
    refused_mark,
)
from tests.unit.modules.retrieval.test_record_query_pack_aliases import (
    AliasPack,
    _install,
)

DASHBOARDS = Path(__file__).resolve().parents[6] / "contracts" / "dashboards"
VECTORS = json.loads((DASHBOARDS / "vectors" / "definitions.json").read_text(encoding="utf-8"))
STORED = sorted((DASHBOARDS / "vectors" / "stored").glob("v*.json"))
SENTINEL = "Zanzibar7731"  # letters and digits only: a name the contract could have had


def _filled(fill: dict[str, Any]) -> list[str]:
    lengths = [length for count, length in fill["lengths"] for _ in range(count)]
    return [str(fill["from"] + i).rjust(length, "0") for i, length in enumerate(lengths)]


def _value(edit: dict[str, Any], scale: float) -> Any:  # noqa: ANN401 -- any part of a JSON document
    if "json" in edit:
        return json.loads(edit["json"])
    if "fill" in edit:
        return _filled(edit["fill"])
    if "repeat" in edit:
        said = edit["repeat"]
        return said.get("before", "") + said["text"] * int(said["times"] * scale) + said.get("after", "")
    if "copies" in edit:
        return [copy.deepcopy(edit["copies"]["of"]) for _ in range(int(edit["copies"]["times"] * scale))]
    if "parts" in edit:
        return {f"k{i}": 1 for i in range(int(edit["parts"] * scale))}
    return edit["value"]


def built(case: dict[str, Any], scale: float = 1) -> dict[str, Any]:
    definition = copy.deepcopy(VECTORS["bases"][case["base"]])
    for edit in case["edits"]:
        *above, last = edit["at"]
        node = definition
        for step in above:
            node = node[step]
        if edit.get("remove"):
            del node[last]
            continue
        value = _value(edit, scale)
        if isinstance(node, list) and last == len(node):
            node.append(value)
        else:
            node[last] = value
    return definition


def _as_stored(raw: dict[str, Any]) -> dict[str, Any]:
    """A draft as a server stores it, but for the cleaning: with an id on every tile."""
    tiles = raw.get("tiles")
    if not isinstance(tiles, list):
        return raw
    return {**raw, "tiles": [{"id": f"t{i + 1}", **tile} if isinstance(tile, dict) else tile for i, tile in enumerate(tiles)]}


def _wire(refusal: Refusal | None) -> dict[str, str] | None:
    if refusal is None:
        return None
    out = {"code": refusal.code, "path": refusal.path}
    return {**out, "use": refusal.use} if refusal.use is not None else out


def _at(definition: Any, path: list[str | int]) -> Any:  # noqa: ANN401 -- any part of a JSON document
    for step in path:
        definition = definition[step]
    return definition


def _cases(form: str) -> list[Any]:
    return [pytest.param(c, id=c["name"]) for c in VECTORS["cases"] if c["form"] == form]


@pytest.mark.parametrize("case", _cases("draft"))
def test_a_draft_is_accepted_or_refused_as_a_whole(case: dict[str, Any]) -> None:
    raw = built(case)
    before = copy.deepcopy(raw)
    issued = frozenset(case.get("issued", ()))
    if "refused" in case:
        with pytest.raises(DefinitionRefused) as refused:
            check_draft(raw, issued=issued)
        assert _wire(refused.value.refusal) == case["refused"]
        return
    definition = check_draft(raw, issued=issued)

    assert raw == before, "the caller's own object is never changed"
    assert definition.unsupported == {}
    for part in case.get("cleaned", ()):
        assert _at(definition.data, part["at"]) == part["value"]
    if "keys" in case:
        assert {name: [[k.kind, k.id] for k in query_keys(q)] for name, q in definition.data["queries"].items()} == case["keys"]
    # Cleaning is done once: what it gives is accepted unchanged.
    assert canonical_json(check_draft(definition.data, issued=issued).data) == canonical_json(definition.data)


@pytest.mark.parametrize("case", _cases("draft"))
def test_a_draft_is_answered_as_a_stored_definition_unless_the_case_is_about_the_writer(case: dict[str, Any]) -> None:
    # The Node reader takes no draft: this is how it is held to these cases too.
    definition = None
    try:
        definition = check_stored(_as_stored(built(case)))
        same = "refused" not in case and all(_at(definition.data, part["at"]) == part["value"] for part in case.get("cleaned", ()))
    except DefinitionRefused as exc:
        same = _wire(exc.refusal) == case.get("refused")
    assert same is not case.get("writer", False)


def _unseen(char: str) -> bool:
    """A character a reader of the file cannot see, or cannot tell from another: a mark that joins the letter before it too."""
    return char not in " \n" and (not char.isprintable() or char in HIDDEN or unicodedata.category(char).startswith("M"))


@pytest.mark.parametrize("path", [
    pytest.param(p, id=p.relative_to(DASHBOARDS).as_posix()) for p in sorted(DASHBOARDS.rglob("*")) if p.is_file()])
def test_a_character_a_reader_cannot_see_is_written_as_an_escape(path: Path) -> None:
    lines = path.read_bytes().decode("utf-8").split("\n")
    raw = [f"line {n}: U+{ord(char):04X}" for n, line in enumerate(lines, 1) for char in sorted(set(filter(_unseen, line)))]
    assert not raw, "write it as a JSON escape"


def test_a_domain_pack_changes_no_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    # Two installs that read one definition differently could not share it; Node knows no packs at all.
    _install(monkeypatch, AliasPack("sample", {"story_points": "points"}, {"OPPORTUNITY": "DEAL"}))
    assert (canonical_field("story_points"), canonical_record_type("OPPORTUNITY")) == ("points", "DEAL")
    for case in VECTORS["cases"]:
        if case["form"] == "draft":
            test_a_draft_is_accepted_or_refused_as_a_whole(case)


@pytest.mark.parametrize("case", _cases("stored"))
def test_a_stored_definition_is_unsupported_no_further_than_it_must_be(case: dict[str, Any]) -> None:
    raw = built(case)
    if "whole" in case:
        with pytest.raises(DefinitionRefused) as refused:
            read_stored(raw)
        assert _wire(refused.value.refusal) == case["whole"]
        with pytest.raises(DefinitionRefused):
            check_stored(raw)
        return
    definition = read_stored(raw)
    refusals = {ref: refusal for ref in (tile["id"] for tile in raw["tiles"]) if (refusal := case["tiles"][ref])}
    assert definition.unsupported == {ref: refusal["code"] for ref, refusal in refusals.items()}
    for before, kept in zip(raw["tiles"], definition.data["tiles"], strict=True):
        assert kept == ({"id": before["id"]} if case["tiles"][before["id"]] else before)
    if refusals:
        # Whoever writes is told where the first one is; whoever shows it only gets each code.
        with pytest.raises(DefinitionRefused) as refused:
            check_stored(raw)
        assert _wire(refused.value.refusal) == next(iter(refusals.values()))
    else:
        assert check_stored(raw).data == definition.data


def _milliseconds(case: dict[str, Any], scale: float) -> float:
    """The work of one answer, the best of three: what else the machine does is not counted."""
    raw, best = built(case, scale), float("inf")
    for _ in range(3):
        with thread_cpu() as spent, contextlib.suppress(DefinitionRefused):
            check_draft(raw)
        best = min(best, spent.seconds * 1000)
    return best


@pytest.mark.parametrize("case", [pytest.param(c, id=c["name"]) for c in VECTORS["cases"] if c.get("hostile")])
def test_a_hostile_definition_is_answered_in_time(case: dict[str, Any]) -> None:
    whole = _milliseconds(case, 1)
    # On a machine too slow for 100 ms, four times the input may at least not take sixteen times the time.
    assert whole <= 100 or whole <= 8 * _milliseconds(case, 0.25)


def test_no_text_is_composed_that_could_not_fit(monkeypatch: pytest.MonkeyPatch) -> None:
    # Composing is the one step whose time could grow with the square of its input.
    lengths: list[int] = []

    def normalize(form: str, text: str) -> str:
        lengths.append(len(text))
        return unicodedata.normalize(form, text)

    monkeypatch.setattr("app.modules.dashboards.contract.unicodedata", SimpleNamespace(normalize=normalize, category=unicodedata.category))
    for case in VECTORS["cases"]:
        if case.get("hostile"):
            with contextlib.suppress(DefinitionRefused):
                check_draft(built(case))
    assert lengths and max(lengths) <= 4 * 1000


def test_no_character_comes_apart_into_more_than_four() -> None:
    # Why a text over four times its limit cannot fit once composed.
    assert max(len(unicodedata.normalize("NFD", chr(code))) for code in range(0x110000)) == 4


UNASSIGNED = next(chr(code) for code in range(0x10000, 0x110000) if unicodedata.category(chr(code)) == "Cn")


@pytest.mark.parametrize("text", [UNASSIGNED, chr(0x16D63) + chr(0x16D67), chr(0x113C2) + chr(0x113C9)], ids=["any", "U+16D63 U+16D67", "U+113C2 U+113C9"])
def test_a_character_this_unicode_does_not_know_is_refused_and_not_kept_to_change_later(text: str) -> None:
    # A later Unicode may compose it, and an edit after an upgrade would then rewrite the value and match other records.
    known = all(unicodedata.category(c) != "Cn" for c in text)
    places: list[tuple[str, dict[str, Any]]] = [
        ("title", {"title": text}),
        ("tiles[1].text", {"tiles": [NUMBER, {"type": "text", "title": "T", "width": "half", "text": text}]}),
        ("queries.q.where[0].in[0]", {"queries": {"q": {"where": [{"field": "labels", "in": [text]}]}}}),
        ("queries.q.where[0].container.ids[0]", {"queries": {"q": {"where": [{"container": {"ids": [text]}}]}}}),
    ]
    for path, part in places:
        draft = {**_with({"where": []}, NUMBER), **part}
        composed = unicodedata.normalize("NFC", text) == text
        if known and (composed or "ids" not in path):
            assert unicodedata.normalize("NFC", text) in json.dumps(check_draft(draft).data, ensure_ascii=False)
        else:
            with pytest.raises(DefinitionRefused) as refused:
                check_draft(draft)
            assert refused.value.refusal == Refusal("wrong_value", path)
        stored = _as_stored(draft)
        assert check_stored(stored).data == stored


def _cleaned(text: str, most: int) -> str:
    """The rule for the text of a text tile, written a second time and letter by letter: the text kept, or the code."""
    out: list[str] = []
    for place, letter in enumerate(text):
        if letter == "\r":
            out.append("\n")
        elif letter != "\n" or text[place - 1 : place] != "\r":
            out.append(letter)
    if any(refused_mark(ord(c)) and c != "\n" for c in out):
        return "wrong_value"
    while out and (out[0] == "\n" or is_space(ord(out[0]))):
        del out[0]
    while out and (out[-1] == "\n" or is_space(ord(out[-1]))):
        del out[-1]
    lines = [c for place, c in enumerate(out) if out[max(0, place - 2) : place + 1] != ["\n"] * 3]
    if all(c == "\n" or is_hidden(ord(c)) for c in lines):
        return "wrong_value"
    kept = unicodedata.normalize("NFC", "".join(lines))
    return "too_long" if len(kept) > most else f"kept {kept}"


def _kept_text(text: str) -> str:
    draft = {**_with({"where": []}, NUMBER), "tiles": [NUMBER, {"type": "text", "title": "T", "width": "half", "text": text}]}
    try:
        return f"kept {check_draft(draft).data['tiles'][1]['text']}"
    except DefinitionRefused as refused:
        return refused.refusal.code


def test_a_text_is_cleaned_as_the_rule_says_and_only_once() -> None:
    rng = random.Random(20261225)
    pieces = ["\r\n", "\r", "\n", "\n", "\n\n\n", " ", "a", "b", "e" + chr(0x301), *map(chr, (0x1F600, 0xA0, 0xFEFF, 0x3000, 0x200B, 0x3164))]
    odd = [*pieces, "\t", *map(chr, (0x85, 0x2028, 0x202E))]
    texts = ["".join(rng.choice(pieces) for _ in range(rng.randint(1, 9))) for _ in range(800)]
    texts += ["".join(rng.choice(odd) for _ in range(5)) for _ in range(200)]
    texts += [x + "x" * n + y for n in (996, 997, 998, 999, 1000, 1001) for x in ("", "\n\n", "a\r\n", "a\n\n\n") for y in ("", "\r\n", "\n\nb", "\r\rb")]

    found = [_kept_text(text) for text in texts]

    assert found == [_cleaned(text, 1000) for text in texts]
    kept = [text.removeprefix("kept ") for text in found if text.startswith("kept ")]
    assert len(kept) > 500
    assert [_kept_text(text) for text in kept] == [f"kept {text}" for text in kept]


def test_nothing_of_what_is_not_supported_leaves_the_reader_but_an_id_and_a_code() -> None:
    hostile = chr(0x202E) + SENTINEL
    definition = read_stored({**VECTORS["bases"]["stored"], "queries": {
        "a": {"where": [{"field": "labels", "in": [SENTINEL], "later": hostile}]}, "b": {"where": []}, "c": {"where": [{SENTINEL: hostile}]}, "d": {"where": []},
    }, "tiles": [
        {"id": "t1", "type": "map", "title": hostile, "layers": ["c", "d"]}, {**NUMBER, "id": "t2", "title": SENTINEL, "query": "a"},
        {**NUMBER, "id": "t3", "query": "b"}, {**NUMBER, "id": "t4", "title": hostile, "query": "b"}]})

    assert definition.data["tiles"] == [{"id": "t1"}, {"id": "t2"}, {**NUMBER, "id": "t3", "query": "b"}, {"id": "t4"}]
    assert definition.data["queries"] == {"b": {"where": []}, "d": {"where": []}}
    assert definition.unsupported == {"t1": "wrong_value", "t2": "unknown_part", "t4": "wrong_value"}
    assert SENTINEL not in repr(definition) and chr(0x202E) not in repr(definition)
    assert definition.tile("t3") == {**NUMBER, "id": "t3", "query": "b"}
    for ref in ("t1", "t2", "t4", "t9", 0):
        with pytest.raises(TileNotRunnable):
            definition.tile(ref)


def test_a_deep_tuple_is_too_deep_and_no_crash() -> None:
    deep: tuple[Any, ...] = ()
    for _ in range(5000):
        deep = (deep,)
    with pytest.raises(DefinitionRefused) as refused:
        check_draft({"title": deep})
    assert refused.value.refusal == Refusal("too_deep", "")


def test_every_released_version_has_a_stored_example_that_still_reads() -> None:
    assert [p.stem for p in STORED] == [f"v{n}" for n in range(1, SCHEMA_VERSION + 1)]
    for path in STORED:
        example = json.loads(path.read_text(encoding="utf-8"))
        assert canonical_json(check_stored(example).data) == canonical_json(example)


def test_every_code_a_refusal_can_carry_has_a_vector() -> None:
    from app.modules.dashboards.generated.enums import REFUSAL_CODES

    seen = {r["code"] for c in VECTORS["cases"] for r in (c.get("refused"), c.get("whole"), *c.get("tiles", {}).values()) if r}
    assert seen == set(REFUSAL_CODES)


@pytest.mark.parametrize(
    ("raw", "code"), [(None, "wrong_value"), ([], "wrong_value"), ("x", "wrong_value"), (1, "wrong_value"), (True, "wrong_value"), (object(), "not_json"), ({"title": object()}, "not_json")],
)
def test_what_is_no_object_is_refused(raw: object, code: str) -> None:
    for read in (check_draft, check_stored, read_stored):
        with pytest.raises(DefinitionRefused) as refused:
            read(raw)
        assert _wire(refused.value.refusal) == {"code": code, "path": ""}


def _with(query: object, tile: object) -> dict[str, Any]:
    return {**VECTORS["bases"]["draft"], "queries": {"q": query}, "tiles": [tile]}


def _schema(name: str) -> dict[str, Any]:
    return bundle(next(s for s in instance_schemas() if s.rel == f"dashboards/{name}.schema.json"))


def _shows_nothing(node: object, path: str) -> bool:
    """The part at ``path`` is a text nobody sees anything of; the schema says so in words."""
    for step in path.removeprefix("queries.q.").removeprefix("tiles[0].").replace("[", ".").replace("]", "").split("."):
        node = node[int(step) if step.isdigit() else step]  # type: ignore[index]
    return isinstance(node, str) and all(c == "\n" or is_hidden(ord(c)) for c in node)


def _one_level() -> dict[str, Any]:
    query = _schema("query")
    condition = query["properties"]["where"]["items"]
    condition["anyOf"] = [c for c in condition["anyOf"] if not {"all_of", "any_of", "not"} & c["properties"].keys()]
    return query


NUMBER = {"type": "number", "title": "N", "width": "half", "query": "q"}


@pytest.mark.timeout(120)  # making the queries of a schema is slow: 15 s on a quick machine
@settings(max_examples=40, deadline=None, derandomize=True, database=None, suppress_health_check=[HealthCheck.too_slow])
@given(query=from_schema(_one_level()))
def test_the_reader_refuses_a_query_of_the_schema_only_for_the_rules_the_schema_leaves_to_it(query: dict[str, Any]) -> None:
    try:
        check_stored(_as_stored(_with(query, NUMBER)))
    except DefinitionRefused as refused:
        found = refused.refusal
        assert (
            (found.code == "too_many" and found.path.endswith((".container", ".parent")))
            or (found.code == "wrong_value" and found.path.endswith((".from", ".to")))  # a day the calendar does not have, or one before the first
            or (found.code == "misplaced" and found.use == "is")  # "me" among the keys
            or (found.code == "wrong_value" and _shows_nothing(query, found.path))
        ), found


@settings(max_examples=100, deadline=None, derandomize=True, database=None, suppress_health_check=[HealthCheck.too_slow])
@given(tile=from_schema(_schema("tile")))
def test_the_reader_refuses_a_tile_of_the_schema_only_for_the_rules_the_schema_leaves_to_it(tile: dict[str, Any]) -> None:
    tile = {**{k: v for k, v in tile.items() if k != "id"}, **({"query": "q"} if "query" in tile else {})}
    whole = _with({"where": []}, tile)
    whole["tiles"].append(NUMBER)
    try:
        check_stored(_as_stored(whole))
    except DefinitionRefused as refused:
        found = refused.refusal
        assert found.path == "tiles[0].sort" or _shows_nothing(tile, found.path), found  # a field that cannot be sorted on


@settings(max_examples=200, deadline=None, derandomize=True, database=None, suppress_health_check=[HealthCheck.too_slow])
@given(definition=definitions())
def test_every_valid_definition_is_kept_as_written(definition: dict[str, Any]) -> None:
    assert canonical_json(check_stored(definition).data) == canonical_json(definition)
    issued = frozenset(tile["id"] for tile in definition["tiles"])
    assert canonical_json(check_draft(definition, issued=issued).data) == canonical_json(definition)


@pytest.mark.parametrize("name", ["query", "tile"])
def test_what_the_schema_refuses_the_reader_refuses(name: str) -> None:
    cases = json.loads((DASHBOARDS / f"{name}.invalid.json").read_text(encoding="utf-8"))
    for case in cases:
        instance = case["instance"]
        with pytest.raises(ValidationError):
            validate_contract(Query if name == "query" else Tile, instance)
        tile = {"id": "t1", **(NUMBER if name == "query" else instance), **({"query": "q"} if name == "query" or "query" in instance else {})}
        with pytest.raises(DefinitionRefused):
            check_stored(_with(instance if name == "query" else {"where": []}, tile))


def _places(node: object, at: tuple[str | int, ...] = ()) -> list[tuple[str | int, ...]]:
    children = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
    return [at, *(p for key, child in children for p in _places(child, (*at, key)))]


def test_an_unknown_part_is_never_ignored_and_stops_only_what_it_concerns() -> None:
    base = json.loads(STORED[-1].read_text(encoding="utf-8"))
    users: dict[str, set[str]] = defaultdict(set)
    for tile in base["tiles"]:
        users[tile.get("query", "")].add(tile["id"])
    checked = 0
    for place in _places(base):
        if not isinstance(_at(base, list(place)), dict):
            continue
        for name in ("brandnew", "Zz-new", "constructor", "0", "rows"):
            raw = copy.deepcopy(base)
            node = _at(raw, list(place))
            if name in node:
                continue
            node[name] = 1
            concerned = ({base["tiles"][int(place[1])]["id"]} if place[:1] == ("tiles",)
                         else users[str(place[1])] if place[:1] == ("queries",) and len(place) > 1 else None)
            checked += 1
            assert _stopped(raw) == concerned, (place, name)
            with pytest.raises(DefinitionRefused):
                check_stored(raw)
    assert checked > 150


def _stopped(raw: dict[str, Any]) -> set[Any] | None:
    """The tiles that are not read, or None when the whole is refused."""
    try:
        return set(read_stored(raw).unsupported)
    except DefinitionRefused:
        return None


@pytest.mark.parametrize("broken", [
    {"where": [], "limit": 1}, {"where": [{"field": "shoe", "in": ["a"]}]}, {"where": [{"sounds_like": "x"}]},
    {"where": [{"field": "due", "to": "start_of_quarter"}]}, {},
], ids=["a part", "a field", "a condition", "a date", "nothing"])
def test_a_query_that_is_not_understood_stops_its_own_tiles_or_the_whole_when_it_has_none(broken: dict[str, Any]) -> None:
    def tile(place: int, query: str) -> dict[str, Any]:
        return {**NUMBER, "id": f"t{place}", "query": query}

    def stopped(*tiles: dict[str, Any]) -> set[Any] | None:
        return _stopped({**VECTORS["bases"]["stored"], "queries": {"a": broken, "b": {"where": []}}, "tiles": list(tiles)})

    assert stopped(tile(1, "a"), tile(2, "b")) == {"t1"}
    assert stopped(tile(1, "a"), tile(2, "a"), tile(3, "b")) == {"t1", "t2"}
    assert stopped(tile(3, "b")) is None
    # Another tile that is not understood may be the one that uses it; what is known of the dashboard is still shown.
    assert stopped(tile(3, "b"), {"id": "t4", "type": "map", "layers": ["a"]}) == {"t4"}
    assert stopped(tile(3, "b"), {**tile(4, "b"), "colour": "red"}) == {"t4"}


def test_a_refusal_never_repeats_what_the_author_wrote(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    base = json.loads(STORED[-1].read_text(encoding="utf-8"))
    refused = 0
    for place in _places(base)[1:]:
        for broken in (f"{SENTINEL}\n", {SENTINEL: SENTINEL}, [SENTINEL, SENTINEL]):
            raw = copy.deepcopy(base)
            _at(raw, list(place[:-1]))[place[-1]] = broken
            try:
                check_stored(raw)
            except DefinitionRefused as exc:
                refused += 1
                assert SENTINEL.lower() not in f"{exc!s} {exc!r} {exc.refusal!r}".lower()
                assert exc.__cause__ is None and (exc.__context__ is None or exc.__suppress_context__)
    assert refused > 200
    assert caplog.records == []


def test_the_words_of_the_error_hold_the_code_and_never_the_authors_name_of_a_query() -> None:
    # An error's words end up in log lines; its path names the query, which is the author's word.
    with pytest.raises(DefinitionRefused) as refused:
        check_stored({**VECTORS["bases"]["stored"], "queries": {"zanzibar": {"where": [], "limit": 5}, "q": {"where": []}, "other": {"where": []}}})
    assert refused.value.refusal == Refusal("unknown_part", "queries.zanzibar.?")
    assert str(refused.value) == "unknown_part"
    assert "zanzibar" not in repr(refused.value)


@settings(max_examples=200, deadline=None, derandomize=True, database=None)
@given(raw=st.recursive(st.none() | st.booleans() | st.integers() | st.floats() | st.text(), lambda c: st.lists(c) | st.dictionaries(st.text(), c), max_leaves=20), place=st.sampled_from(_places(json.loads(STORED[-1].read_text(encoding="utf-8")))[1:]))
def test_whatever_a_part_holds_the_reader_answers(raw: object, place: tuple[str | int, ...]) -> None:
    definition = json.loads(STORED[-1].read_text(encoding="utf-8"))
    _at(definition, list(place[:-1]))[place[-1]] = raw
    for read in (check_draft, check_stored, read_stored):
        with contextlib.suppress(DefinitionRefused):
            read(definition)
