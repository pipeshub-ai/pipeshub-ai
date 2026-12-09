"""How the gateway reads a tool's argument schema before it checks arguments with it (G-148, cycle 54).

``$dynamicRef`` as the 2020-12 core spec uses it (a strict tree, a generic list, a meta-schema) must be accepted
and answered as stock jsonschema answers; a schema that stock cannot use (a reference that does not resolve from
where a ``$dynamicRef`` can put it) is refused up front, the same in every order of the keys; the depth limit counts
schemas, not data; and a draft-07 resource embedded in a 2020-12 schema is decided up front as well.
"""

from __future__ import annotations

import itertools
import logging
from typing import TYPE_CHECKING, Any

import pytest
from jsonschema import (
    Draft3Validator,
    Draft4Validator,
    Draft6Validator,
    Draft7Validator,
    Draft202012Validator,
    _legacy_keywords,
)
from referencing import Registry
from referencing.jsonschema import (
    DRAFT3,
    DRAFT4,
    DRAFT6,
    DRAFT7,
    DRAFT201909,
    DRAFT202012,
)

from harness_core.gateway import arguments as gateway_arguments
from harness_core.gateway.arguments import ArgumentCheck, SchemaRefusal

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _fresh_decisions() -> Iterator[None]:
    """What the process kept about a schema, and what it logged once, must not carry from one test to the next."""
    from harness_core.gateway import rust_patterns

    def reset() -> None:
        gateway_arguments._shared.clear()  # pyright: ignore[reportPrivateUsage]
        gateway_arguments._reported.clear()  # pyright: ignore[reportPrivateUsage]
        rust_patterns._cache.clear()  # pyright: ignore[reportPrivateUsage]
        rust_patterns._logged.clear()  # pyright: ignore[reportPrivateUsage]

    reset()
    yield
    reset()


_TREE: dict[str, Any] = {
    "$id": "https://example.com/tree",
    "$dynamicAnchor": "node",
    "type": "object",
    "properties": {
        "data": True,
        "children": {"type": "array", "items": {"$dynamicRef": "#node"}},
    },
}
_STRICT_TREE: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://example.com/strict-tree",
    "$dynamicAnchor": "node",
    "$ref": "tree",
    "unevaluatedProperties": False,
    "$defs": {"tree": _TREE},
}
_GENERIC_LIST: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "properties": {"names": {"$ref": "#/$defs/strlist"}},
    "$defs": {
        "list": {
            "$id": "list",
            "$defs": {"item": {"$dynamicAnchor": "item", "not": True}},
            "type": "array",
            "items": {"$dynamicRef": "#item"},
        },
        "strlist": {
            "$id": "strlist",
            "$ref": "list",
            "$defs": {"item": {"$dynamicAnchor": "item", "type": "string"}},
        },
    },
}
_META_ARGUMENT: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "required": ["schema"],
    "properties": {"schema": {"$ref": "https://json-schema.org/draft/2020-12/schema"}},
}


def _stock(schema: dict[str, Any], arguments: dict[str, Any]) -> bool:
    return Draft202012Validator(schema, registry=Registry()).is_valid(arguments)


def _stock_with_metaschemas(schema: dict[str, Any], arguments: dict[str, Any]) -> bool:
    return Draft202012Validator(schema).is_valid(arguments)


@pytest.mark.parametrize(
    ("schema", "arguments"),
    [
        (_STRICT_TREE, {"children": [{"data": 1}]}),
        (_STRICT_TREE, {"children": [{"daat": 1}]}),
        (_STRICT_TREE, {"children": [{"children": [{"data": 1}]}]}),
        (_STRICT_TREE, {"children": [{"children": [{"nope": 1}]}]}),
        (_GENERIC_LIST, {"names": ["a", "b"]}),
        (_GENERIC_LIST, {"names": [1]}),
        (_GENERIC_LIST, {"names": ["a", 2]}),
        (_GENERIC_LIST, {"names": []}),
    ],
)
def test_the_spec_s_own_dynamic_reference_examples_are_accepted_as_stock_accepts_them(
    schema: dict[str, Any], arguments: dict[str, Any]
) -> None:
    result = ArgumentCheck().check("tool", schema, arguments)
    assert not any(isinstance(error, SchemaRefusal) for error in result), result
    assert (result == ()) == _stock(schema, arguments)


@pytest.mark.parametrize(
    ("arguments", "valid"),
    [
        ({"schema": {"type": "object"}}, True),
        ({"schema": {"type": "string", "minLength": 2}}, True),
        ({"schema": True}, True),
        ({"schema": {"type": "nonsense"}}, False),
        ({"schema": {"minLength": -1}}, False),
        ({"schema": {"properties": {"a": {"type": "nonsense"}}}}, False),
        ({}, False),
    ],
)
def test_a_tool_argument_that_is_a_json_schema_by_ref_to_the_meta_schema_is_checked_not_refused(
    arguments: dict[str, Any], valid: bool
) -> None:
    result = ArgumentCheck().check("tool", _META_ARGUMENT, arguments)
    assert not any(isinstance(error, SchemaRefusal) for error in result), result
    assert (result == ()) is valid is _stock_with_metaschemas(_META_ARGUMENT, arguments)


def test_the_meta_schema_reference_is_read_once_per_process_not_per_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[int] = []
    real = ArgumentCheck._compile  # pyright: ignore[reportPrivateUsage]

    def counted(schema: Any) -> Any:  # noqa: ANN401
        reads.append(1)
        return real(schema)

    monkeypatch.setattr(ArgumentCheck, "_compile", staticmethod(counted))
    for _ in range(3):
        assert (
            ArgumentCheck().check(
                "tool", _META_ARGUMENT, {"schema": {"type": "object"}}
            )
            == ()
        )
    assert reads == [1]


_X = "http://x/"
_HUGE = r"^\w{1,5000}$"


def _qualified(
    order: tuple[str, str], defs_order: tuple[str, str], variant: str
) -> dict[str, Any]:
    """A ``$dynamicRef`` that names its resource (``http://x/B#node``) beside a second ``node`` anchor whose
    reference only resolves from where the first one stands."""
    inside = {"z": {"$ref": "#/x-doc/p" if variant == "pattern" else "#/$defs/only"}}
    b: dict[str, Any] = {
        "$id": _X + "B",
        "$dynamicAnchor": "node",
        "type": "object",
        "properties": {"kid": {"$dynamicRef": _X + "B#node"}},
        "x-doc": {"p": {"type": "string", "pattern": _HUGE}},
    }
    c: dict[str, Any] = {
        "$id": _X + "C",
        "$ref": _X + "B",
        "$defs": {
            "n": {"$dynamicAnchor": "node", "type": "object", "properties": inside},
            "only": {"type": "integer"},
        },
        "x-doc": {"p": {"type": "string"}},
    }
    properties = {"a": {"$ref": _X + "B"}, "c": {"$ref": _X + "C"}}
    defs = {"B": b, "C": c}
    return {
        "$id": _X + "root",
        "type": "object",
        "properties": {key: properties[key] for key in order},
        "$defs": {key: defs[key] for key in defs_order},
    }


@pytest.mark.parametrize("variant", ["pattern", "ref"])
def test_a_dynamic_reference_that_names_its_resource_gives_one_verdict_in_every_order(
    variant: str,
) -> None:
    calls: list[dict[str, Any]] = [
        {"a": {"kid": {}}},
        {"c": {"kid": {}}},
        {"c": {"kid": {"z": "s"}}},
        {"a": {"kid": {}}},
    ]
    verdicts = set()
    for order in itertools.permutations("ac"):
        for defs_order in itertools.permutations("BC"):
            schema = _qualified(order, defs_order, variant)  # type: ignore[arg-type]
            check = ArgumentCheck()
            verdicts.add(
                tuple(tuple(check.check("tool", schema, call)) for call in calls)
            )
    assert len(verdicts) == 1
    (verdict,) = verdicts
    assert all(
        len(each) == 1 and isinstance(each[0], SchemaRefusal) for each in verdict
    )


def test_a_valid_override_through_a_qualified_dynamic_reference_is_accepted_in_every_order() -> (
    None
):
    for order in itertools.permutations("ac"):
        schema = _qualified(order, ("B", "C"), "ref")  # type: ignore[arg-type]
        schema["$defs"]["C"]["$defs"]["n"]["properties"] = {}
        check = ArgumentCheck()
        for call in (
            {"a": {"kid": {}}},
            {"c": {"kid": {}}},
            {"c": {"kid": {"z": "s"}}},
        ):
            assert check.check("tool", schema, call) == ()
            assert _stock(schema, call)


_DRAFT_7 = "http://json-schema.org/draft-07/schema#"


@pytest.mark.parametrize(
    "embedded",
    [
        {"$schema": _DRAFT_7, "$id": "urn:u:1", "$ref": "#"},
        {
            "$schema": _DRAFT_7,
            "$id": "urn:u:1",
            "$ref": "#/definitions/d",
            "definitions": {"d": {"type": "integer"}},
        },
    ],
)
def test_a_draft_7_resource_with_an_id_beside_its_ref_inside_2020_12_is_decided_up_front(
    embedded: dict[str, Any],
) -> None:
    """Draft 7 reads ``$id`` beside ``$ref`` as nothing, 2020-12 as a new base: stock raises on the call that reaches
    it, so the tool is refused up front, for every call alike."""
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"x": embedded, "y": {"type": "integer"}},
    }
    with pytest.raises(Exception):  # noqa: B017 - whichever referencing error stock wraps it in
        Draft202012Validator(schema, registry=Registry()).is_valid({"x": 1})
    check = ArgumentCheck()
    verdicts = [
        check.check("tool", schema, call)
        for call in ({"y": "s"}, {"x": 1}, {"y": 1}, {})
    ]
    assert all(
        len(each) == 1 and isinstance(each[0], SchemaRefusal) for each in verdicts
    )
    assert len({tuple(each) for each in verdicts}) == 1


def test_a_draft_7_resource_with_an_id_and_no_ref_is_unaffected() -> None:
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"x": {"$schema": _DRAFT_7, "$id": "urn:u:2", "type": "integer"}},
    }
    check = ArgumentCheck()
    assert check.check("tool", schema, {"x": 1}) == ()
    assert check.check("tool", schema, {"x": "s"}) != ()


def _plain(levels: int, *, nullable: bool = False) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "string"}
    for _ in range(levels):
        inner = {"type": "object", "properties": {"a": schema}}
        schema = {"anyOf": [inner, {"type": "null"}]} if nullable else inner
    return schema


def _value(levels: int) -> Any:  # noqa: ANN401
    value: Any = "v"
    for _ in range(levels):
        value = {"a": value}
    return value


def test_main_s_79_plain_object_levels_are_still_accepted() -> None:
    schema = _plain(79)
    assert ArgumentCheck().check("tool", schema, {"a": _value(78)}) == ()
    assert ArgumentCheck().check("tool", schema, {"a": 1}) != ()


def test_an_inline_nullable_model_sixteen_levels_deep_is_accepted() -> None:
    schema = _plain(16, nullable=True)
    check = ArgumentCheck()
    assert check.check("tool", schema, {"a": _value(15)}) == ()
    assert check.check("tool", schema, {"a": 1}) != ()


def test_data_keywords_do_not_count_as_nesting() -> None:
    deep: Any = {"leaf": 1}
    for _ in range(200):
        deep = {"inner": deep}
    schema = {
        "type": "object",
        "properties": {
            "x": {
                "type": "object",
                "examples": [deep],
                "default": deep,
                "const": deep,
                "enum": [deep],
            },
            "default": {"type": "integer"},
        },
    }
    check = ArgumentCheck()
    assert check.check("tool", schema, {"default": 1}) == ()
    assert check.check("tool", schema, {"default": "s"}) != ()


def test_a_property_named_like_a_data_keyword_is_a_schema_position() -> None:
    schema = _plain(100)
    schema = {"type": "object", "properties": {"examples": schema}}
    (refusal,) = ArgumentCheck().check("tool", schema, {})
    assert "nested too deeply" in refusal.problem


def test_the_depth_of_a_schema_counts_schemas_not_name_maps_or_lists() -> None:
    depth = gateway_arguments._depth  # pyright: ignore[reportPrivateUsage]
    assert depth({"type": "object"}, 100) == 1
    assert depth({"properties": {"a": {"type": "integer"}}}, 100) == 2
    assert depth({"allOf": [{"anyOf": [{"type": "integer"}]}]}, 100) == 3
    assert depth({"examples": [{"a": {"b": {"c": 1}}}]}, 100) == 1
    assert depth(_plain(300), 80) > 80  # stops just past the limit


def test_the_drafts_that_ignore_siblings_of_ref_are_the_ones_the_library_says() -> None:
    """The walk follows jsonschema in which drafts read a ``$ref`` alone; pin the list against the library's own."""
    library = {
        id(spec)
        for spec, cls in (
            (DRAFT3, Draft3Validator),
            (DRAFT4, Draft4Validator),
            (DRAFT6, Draft6Validator),
            (DRAFT7, Draft7Validator),
            (DRAFT201909, gateway_arguments.Draft201909Validator),
            (DRAFT202012, Draft202012Validator),
        )
        if cls._APPLICABLE_VALIDATORS is _legacy_keywords.ignore_ref_siblings  # pyright: ignore[reportPrivateUsage]
    }
    assert library == set(gateway_arguments._REF_SIBLINGS_IGNORED)  # pyright: ignore[reportPrivateUsage]


def test_an_unreadable_schema_is_reported_once_per_process_not_once_per_tool_instance(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gateway_arguments._reported.clear()  # pyright: ignore[reportPrivateUsage]
    broken = {"type": "object", "properties": {"r": {"$ref": "#/$defs/missing"}}}
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            ArgumentCheck().check("tool", broken, {})
    assert [r.getMessage() for r in caplog.records].count(
        "gateway.schema_unreadable"
    ) == 1
