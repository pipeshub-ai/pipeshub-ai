"""The Tool Gateway checks arguments with stock jsonschema and Python's ``re`` (G-148, owner decision O-172).

What is kept on top of stock, and what stock does, pinned: a ``$ref`` is never fetched; a call that reaches a
``$ref`` that does not resolve is refused, never accepted; the spec's own ``$dynamicRef`` examples, a ``$ref`` to
the meta-schema and a draft-07 ``$id`` beside a ``$ref`` are read as stock reads them; every golden MCP tool schema
gets stock's verdict; and the one known gap (Python's ``$`` also matches before a final newline) is written down
as a test so the module's docstring stays true.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from jsonschema.validators import validator_for
from referencing import Registry

import harness_core.gateway.arguments as gateway_arguments
from harness_core.gateway.arguments import ArgumentCheck, SchemaRefusal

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


def _stock_valid(schema: dict[str, Any], arguments: dict[str, Any]) -> bool:
    cls = validator_for(schema, default=Draft202012Validator)
    return cls(schema, registry=Registry()).is_valid(arguments)


@pytest.mark.parametrize(
    ("schema", "arguments"),
    [
        (_STRICT_TREE, {"children": [{"data": 1}]}),
        (_STRICT_TREE, {"children": [{"daat": 1}]}),
        (_STRICT_TREE, {"children": [{"children": [{"nope": 1}]}]}),
        (_GENERIC_LIST, {"names": ["a", "b"]}),
        (_GENERIC_LIST, {"names": [1]}),
        (_GENERIC_LIST, {"names": []}),
    ],
)
def test_the_spec_s_own_dynamic_reference_examples_are_judged_as_stock_judges_them(
    schema: dict[str, Any], arguments: dict[str, Any]
) -> None:
    result = ArgumentCheck().check("tool", schema, arguments)
    assert not any(isinstance(error, SchemaRefusal) for error in result), result
    assert (result == ()) == _stock_valid(schema, arguments)


@pytest.mark.parametrize(
    ("arguments", "valid"),
    [
        ({"schema": {"type": "object"}}, True),
        ({"schema": True}, True),
        ({"schema": {"type": "nonsense"}}, False),
        ({"schema": {"minLength": -1}}, False),
        ({}, False),
    ],
)
def test_a_tool_argument_that_is_a_json_schema_by_ref_to_the_meta_schema_is_checked(
    arguments: dict[str, Any], valid: bool
) -> None:
    result = ArgumentCheck().check("tool", _META_ARGUMENT, arguments)
    assert not any(isinstance(error, SchemaRefusal) for error in result), result
    assert (result == ()) is valid
    assert valid is _stock_valid(_META_ARGUMENT, arguments)


_DRAFT_7 = "http://json-schema.org/draft-07/schema#"


def test_a_pure_draft_7_schema_with_an_id_beside_its_ref_is_accepted_as_stock_accepts_it() -> (
    None
):
    """Draft 7 reads ``$id`` beside ``$ref`` as nothing: ``#/definitions/a`` is the document's own."""
    schema = {
        "$schema": _DRAFT_7,
        "definitions": {"a": {"type": "integer"}},
        "properties": {"p": {"$id": "http://y/o.json", "$ref": "#/definitions/a"}},
    }
    check = ArgumentCheck()
    assert check.check("tool", schema, {"p": 1}) == ()
    (error,) = check.check("tool", schema, {"p": "s"})
    assert not isinstance(error, SchemaRefusal)
    assert (_stock_valid(schema, {"p": 1}), _stock_valid(schema, {"p": "s"})) == (
        True,
        False,
    )


def test_a_draft_7_resource_with_an_id_beside_its_ref_inside_2020_12_is_judged_as_stock_judges_it() -> (
    None
):
    """Stock raises on the call that reaches ``#`` there (2020-12 rebases at the ``$id``); a call that does not reach
    it is judged normally. Nothing is accepted that stock would not accept."""
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "x": {"$schema": _DRAFT_7, "$id": "urn:u:1", "$ref": "#"},
            "y": {"type": "integer"},
        },
    }
    check = ArgumentCheck()
    assert check.check("tool", schema, {"y": 1}) == ()
    assert check.check("tool", schema, {"y": "s"}) != ()
    reaching = check.check("tool", schema, {"x": 1})
    assert len(reaching) == 1 and isinstance(reaching[0], SchemaRefusal)


def test_a_remote_ref_is_never_fetched_and_the_call_that_reaches_it_is_refused() -> (
    None
):
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"type": "integer"}')

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002, ANN401
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/secret"
        schema = {"type": "object", "properties": {"r": {"$ref": url}}}
        check = ArgumentCheck()
        for call in ({"r": "x"}, {"r": 1}):  # per call, whatever the value
            (error,) = check.check("tool", schema, call)
            assert isinstance(error, SchemaRefusal)
            assert url in error.problem
        assert (
            check.check("tool", schema, {}) == ()
        )  # a call that does not reach it is judged as stock judges it
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
    assert requests == []


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"q": {"$ref": "#/$defs/missing"}}},
        {"type": "object", "properties": {"q": {"$ref": "other.json"}}},
        {
            "type": "object",
            "properties": {"q": {"type": "string", "$ref": "#/definitions/gone"}},
        },
        {
            "type": "object",
            "properties": {"q": {"$dynamicRef": "#nowhere", "type": "integer"}},
            "$defs": {},
        },
    ],
)
def test_a_call_that_reaches_a_reference_that_does_not_resolve_is_never_accepted(
    schema: dict[str, Any],
) -> None:
    check = ArgumentCheck()
    for value in ("q", 1, ["x"]):
        arguments: dict[str, Any] = {"q": value}
        result = check.check("tool", schema, arguments)
        if result:
            assert len(result) == 1 and isinstance(result[0], SchemaRefusal), result
        # a `$dynamicRef` that names no anchor falls back to the static target, as in stock: only a refusal or stock's
        # own verdict is possible, never an acceptance stock would not give
        assert (result == ()) == (_stock_or_unresolved(schema, arguments) is True)


def _stock_or_unresolved(
    schema: dict[str, Any], arguments: dict[str, Any]
) -> bool | None:
    try:
        return _stock_valid(schema, arguments)
    except Exception:
        return None


def test_the_refusal_is_per_call_not_remembered_for_the_tool() -> None:
    schema = {
        "type": "object",
        "properties": {"a": {"$ref": "#/$defs/missing"}, "b": {"type": "integer"}},
    }
    check = ArgumentCheck()
    assert check.check("tool", schema, {"b": "s"}) != ()  # a field error, not a refusal
    assert not isinstance(check.check("tool", schema, {"b": "s"})[0], SchemaRefusal)
    assert isinstance(check.check("tool", schema, {"a": 1})[0], SchemaRefusal)
    assert check.check("tool", schema, {"b": 1}) == ()


def test_known_gap_python_re_lets_a_dollar_match_before_a_final_newline() -> None:
    """Accepted and documented in the module docstring: pydantic (Rust) and zod refuse ``"x\\n"`` for ``^x$``; the
    gateway, which is Python's ``re``, does not. First-party contract schemas do not depend on it."""
    schema = {
        "type": "object",
        "properties": {"p": {"type": "string", "pattern": "^x$"}},
    }
    check = ArgumentCheck()
    assert check.check("tool", schema, {"p": "x"}) == ()
    assert check.check("tool", schema, {"p": "x\n"}) == ()  # the gap
    assert check.check("tool", schema, {"p": "y"}) != ()
    assert "Known gap" in (gateway_arguments.__doc__ or "")


_GOLDEN = (
    Path(__file__).resolve().parents[6]
    / "integration-tests"
    / "response-validation"
    / "mcp"
    / "golden"
)


def _input_schemas(node: object) -> list[tuple[str, dict[str, Any]]]:
    found: list[tuple[str, dict[str, Any]]] = []
    if isinstance(node, dict):
        found.extend(
            (str(node.get("name")), node[key])
            for key in ("inputSchema", "input_schema")
            if isinstance(node.get(key), dict)
        )
        for value in node.values():
            found.extend(_input_schemas(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_input_schemas(value))
    return found


def test_every_golden_mcp_tool_schema_gets_stock_jsonschemas_verdict() -> None:
    schemas = [
        pair
        for path in sorted(_GOLDEN.glob("*.json"))
        for pair in _input_schemas(json.loads(path.read_text("utf-8")))
    ]
    assert len(schemas) >= 90, (
        f"found only {len(schemas)} golden tool schemas: the walk is broken"
    )
    for name, schema in schemas:
        for arguments in ({}, {"q": "x"}):
            result = ArgumentCheck().check(name, schema, arguments)
            assert not any(isinstance(error, SchemaRefusal) for error in result), (
                name,
                result,
            )
            assert (result == ()) == _stock_valid(
                schema, _lenient_copy(schema, arguments)
            ), (name, arguments)


def _lenient_copy(schema: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    from harness_core.gateway.arguments import _lenient  # pyright: ignore[reportPrivateUsage]

    return _lenient(schema, dict(arguments))  # type: ignore[return-value]


def test_a_reference_that_leads_back_to_itself_is_refused_not_left_to_fail() -> None:
    """Stock follows ``{"$ref": "#/properties/a"}`` inside ``properties.a`` until the stack runs out."""
    schema = {
        "type": "object",
        "properties": {"a": {"$ref": "#/properties/a"}, "b": {"type": "integer"}},
    }
    check = ArgumentCheck()
    (error,) = check.check("tool", schema, {"a": 1})
    assert isinstance(error, SchemaRefusal) and "leads back to itself" in error.problem
    assert (
        check.check("tool", schema, {"b": 1}) == ()
    )  # a call that does not reach it is judged as stock judges it


@pytest.mark.parametrize("data", [[1], "text", 5, None])
def test_a_reference_that_resolves_to_data_not_a_schema_is_refused_not_left_to_fail(
    data: object,
) -> None:
    schema = {
        "type": "object",
        "properties": {"a": {"$ref": "#/x-data"}, "b": {"type": "integer"}},
        "x-data": data,
    }
    check = ArgumentCheck()
    (error,) = check.check("tool", schema, {"a": 1})
    assert isinstance(error, SchemaRefusal) and "not a schema" in error.problem
    assert check.check("tool", schema, {"b": 1}) == ()
