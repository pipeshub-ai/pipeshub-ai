"""C4: instances generated from each schema validate in the generated pydantic and zod models."""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis_jsonschema import from_schema
from jsonschema import Draft202012Validator

from harness_core.contracts import RESERVED_KEY, dump_contract, validate_contract
from harness_core.contracts.canonical_json import canonical_json

from .support import (
    CONTRACTS,
    ContractSchema,
    bundle,
    instance_schemas,
    node_available,
    run_node,
    validator,
)

MAX_EXAMPLES = 40


_NO_RESERVED_KEY = {"not": {"const": RESERVED_KEY}}
_OPAQUE_OBJECT = {
    "type": "object",
    "maxProperties": 3,
    "propertyNames": _NO_RESERVED_KEY,
    "additionalProperties": {"type": ["string", "boolean", "null"]},
}


def _is_object(node: dict[str, Any]) -> bool:
    kind = node.get("type")
    return kind == "object" or (isinstance(kind, list) and "object" in kind)


def _names_free_keys(node: dict[str, Any]) -> bool:
    """An object node (``type`` "object", or a list holding it) whose keys are not all named in ``properties``."""
    return _is_object(node) and (node.get("additionalProperties") is not False or "patternProperties" in node)


def _merge_all_of(node: dict[str, Any]) -> dict[str, Any]:
    # Typed events narrow InlineEnvelope's type/writer/data; merge so `data` is only the typed one.
    if "allOf" not in node:
        return node
    merged: dict[str, Any] = {}
    for part in [*node["allOf"], {k: v for k, v in node.items() if k != "allOf"}]:
        merged = {
            **merged,
            **part,
            "properties": {**merged.get("properties", {}), **part.get("properties", {})},
            "required": sorted({*merged.get("required", []), *part.get("required", [])}),
        }
    return merged


def _for_generation(node: object) -> object:
    # Python's `$` also matches before a trailing newline; pydantic (Rust regex) and zod do not.
    # Generate with `\Z` so instances follow the stricter reading every validator shares.
    # Free-form payloads (data, receipt, args, extension bodies) are opaque to the contract;
    # bounding them keeps generation fast and stable.
    if isinstance(node, dict):
        node = _merge_all_of(node)
        if _is_object(node) and not {"properties", "patternProperties", "additionalProperties"} & node.keys():
            # A union type (question.asked's toolData: object or string) keeps its other types.
            return {**node, **_OPAQUE_OBJECT, "type": node["type"]}
        out = {k: _for_generation(v) for k, v in node.items()}
        if _names_free_keys(out):
            # The reserved key is rejected outside the schemas (canonical_json, validate_contract), so it is
            # excluded here too, alongside any key rule the schema has of its own (run-spec's `mcp.pins`).
            out["propertyNames"] = (
                {"allOf": [out["propertyNames"], _NO_RESERVED_KEY]} if "propertyNames" in out else _NO_RESERVED_KEY
            )
        pattern = out.get("pattern")
        if isinstance(pattern, str) and pattern.endswith("$"):
            out["pattern"] = pattern[:-1] + r"\Z"
        return out
    if isinstance(node, list):
        return [_for_generation(v) for v in node]
    return node


def _generate(schema: ContractSchema) -> list[Any]:
    model = schema.model()
    seen: list[Any] = []

    @settings(
        max_examples=MAX_EXAMPLES,
        derandomize=True,
        database=None,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much, HealthCheck.data_too_large],
    )
    @given(from_schema(_for_generation(bundle(schema))))
    def check(instance: object) -> None:
        parsed = validate_contract(model, instance)
        assert canonical_json(dump_contract(parsed)) == canonical_json(instance)
        seen.append(instance)

    check()
    return seen


# The largest schemas take most of the default 30 s to generate on an idle host (resolved-run-config: 17 s),
# and a timeout inside generation surfaces as hypothesis's FlakyStrategyDefinition, not as a timeout.
@pytest.mark.timeout(180)
@pytest.mark.parametrize("schema", instance_schemas(), ids=str)
def test_generated_instances_validate_in_pydantic_and_zod(schema: ContractSchema) -> None:
    # Both validators read the instances generated here, once. A separate zod test over every schema reused only
    # what its own xdist worker had generated and regenerated the rest (~230 s of CPU), up to its timeout.
    instances = _generate(schema)
    assert instances
    reason = node_available()
    if reason is not None:
        pytest.skip(f"pydantic accepted {len(instances)} instances; zod not checked: {reason}")
    items = [canonical_json(i) for i in instances]
    results = run_node("parse", [{"schema": schema.rel, "json": b.decode("utf-8")} for b in items])
    rejected = [(b, r["error"]) for b, r in zip(items, results, strict=True) if not r["ok"]]
    assert rejected[:3] == []
    assert [r["canonical"].encode("utf-8") for r in results] == items


def test_generation_never_offers_the_reserved_key_where_a_schema_has_its_own_key_rule() -> None:
    # run-spec's `mcp.pins` limits its keys' length; generation kept that rule and dropped the reserved-key one.
    keys = Draft202012Validator(
        _for_generation({"type": "object", "propertyNames": {"minLength": 1}, "additionalProperties": {"type": "string"}})
    )

    assert not keys.is_valid({RESERVED_KEY: "x"})
    assert not keys.is_valid({"": "x"})
    assert keys.is_valid({"a": "x"})


def _free_key_objects(node: object) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if _names_free_keys(item):
                found.append(item)
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return found


@pytest.mark.parametrize("schema", instance_schemas(), ids=str)
def test_generation_never_names_a_key_canonical_json_refuses(schema: ContractSchema) -> None:
    # Every object generation can give a key it does not name refuses the key canonical_json refuses, and bounds those
    # keys' values: free-form values (no additionalProperties) are any JSON, whose own objects can hold the key.
    objects = _free_key_objects(_for_generation(bundle(schema)))
    admitted = [
        o for o in objects
        if Draft202012Validator(o["propertyNames"]).is_valid(RESERVED_KEY) or o.get("additionalProperties", True) in (True, {})
    ]
    assert admitted == []


def test_generation_never_offers_the_reserved_key_where_only_patterns_or_a_union_type_name_the_keys() -> None:
    pattern_only = _for_generation({"type": "object", "additionalProperties": False, "patternProperties": {"^_": {}}})
    assert isinstance(pattern_only, dict)
    assert not Draft202012Validator(pattern_only["propertyNames"]).is_valid(RESERVED_KEY)
    object_or_text = _for_generation({"type": ["object", "string"]})  # question.asked's toolData
    assert object_or_text == {**_OPAQUE_OBJECT, "type": ["object", "string"]}
    bounded = Draft202012Validator(object_or_text)
    assert bounded.is_valid("text") and bounded.is_valid({"a": None})
    assert not bounded.is_valid({RESERVED_KEY: "x"}) and not bounded.is_valid({"a": {RESERVED_KEY: 1}})


def _schema(rel: str) -> ContractSchema:
    return next(s for s in instance_schemas() if s.path == CONTRACTS / rel)


def _wire_carries(schema: ContractSchema, instance: object) -> None:
    # Whatever the schema accepts must parse and round-trip through canonical JSON.
    if validator(schema).is_valid(instance):
        assert canonical_json(dump_contract(validate_contract(schema.model(), instance))) == canonical_json(instance)


_SESSION_ERASED = _schema("core/events/session.erased.schema.json")
_USAGE_RECORDED = _schema("core/events/usage.recorded.schema.json")
_GENERATED_SETTINGS = settings(max_examples=MAX_EXAMPLES, derandomize=True, database=None, deadline=None)


# CPD-2 §6 and CP-SKEL: a count above 2^53 that canonical JSON (and JavaScript) cannot carry exactly.
@example({**_SESSION_ERASED.examples[1], "data": {"reason": "retention", "counts": {"events": 2**53 + 1}}})
@_GENERATED_SETTINGS
@given(from_schema(_for_generation(bundle(_SESSION_ERASED))))
def test_c4_session_erased_admits_only_what_the_wire_carries(instance: object) -> None:
    _wire_carries(_SESSION_ERASED, instance)


# A whole-dollar amount parses as an int, so an unbounded Usd fails the same way.
@example({**_USAGE_RECORDED.examples[0], "data": {**_USAGE_RECORDED.examples[0]["data"], "costUsd": 2**53 + 1}})
@_GENERATED_SETTINGS
@given(from_schema(_for_generation(bundle(_USAGE_RECORDED))))
def test_c4_usage_recorded_admits_only_what_the_wire_carries(instance: object) -> None:
    _wire_carries(_USAGE_RECORDED, instance)
