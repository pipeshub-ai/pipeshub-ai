"""G-148: the gateway matches a tool schema's regexes with the engine pydantic uses, so its verdict is the models'.

Python's ``re`` and the Rust ``regex`` crate behind pydantic-core read some patterns differently (``$`` also
matches before a final newline in Python only), so ``"/cache\\n"`` passed ``^/[^ ]+$`` at the Tool Gateway and was
then refused by the pydantic and zod models that parse the same document. The schema is not rewritten: ``pattern``,
``patternProperties`` and ``additionalProperties`` use pydantic-core's own matcher, and ``$ref`` resolves as in
stock ``jsonschema``.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from pydantic_core import SchemaValidator, core_schema

from harness_core.gateway.arguments import ArgumentCheck

_RUN_SPEC = (
    Path(__file__).resolve().parents[6]
    / "contracts/harness/ext/pipeshub/run-spec.schema.json"
)


def _cache_path_pattern() -> str:
    schema = json.loads(_RUN_SPEC.read_text(encoding="utf-8"))
    pattern = schema["$defs"]["Environment"]["properties"]["cachePaths"]["items"][
        "pattern"
    ]
    assert isinstance(pattern, str) and pattern.endswith("$")
    return pattern


def _schema(pattern: str, **extra: str) -> dict[str, Any]:
    return {
        **extra,
        "type": "object",
        "properties": {"path": {"type": "string", "pattern": pattern}},
        "required": ["path"],
    }


def _problems(schema: dict[str, Any], path: str) -> list[str]:
    return [e.problem for e in ArgumentCheck().check("tool", schema, {"path": path})]


def _pydantic(pattern: str) -> SchemaValidator | None:
    """pydantic's matcher for ``pattern``, or ``None`` where the Rust engine has no such construct."""
    try:
        return SchemaValidator(core_schema.str_schema(pattern=pattern))
    except Exception:
        return None


def _expected(pattern: str, pydantic: SchemaValidator | None, value: str) -> bool:
    """pydantic's verdict; where Rust cannot compile the pattern, Python's ``re`` (what the gateway falls back to)."""
    if pydantic is not None:
        return _pydantic_accepts(pydantic, value)
    try:
        return re.search(pattern, value) is not None
    except re.error:
        return True


def _pydantic_accepts(validator: SchemaValidator, value: str) -> bool:
    try:
        validator.validate_python(value)
    except Exception:
        return False
    return True


@pytest.mark.parametrize("path", ["/cache\n", "/cache\n\n", "/ca\nche"])
def test_a_value_ending_in_a_newline_does_not_match_a_dollar_anchored_pattern(
    path: str,
) -> None:
    (problem,) = _problems(_schema(_cache_path_pattern()), path)
    assert "does not match the pattern" in problem


def test_a_clean_value_still_matches() -> None:
    assert _problems(_schema(_cache_path_pattern()), "/cache") == []


@pytest.mark.parametrize(
    "draft",
    [
        "http://json-schema.org/draft-07/schema#",
        "https://json-schema.org/draft/2019-09/schema",
    ],
)
def test_an_older_draft_reads_the_pattern_the_same_way(draft: str) -> None:
    assert _problems(_schema("^[A-Z]+$", **{"$schema": draft}), "AB\n") != []
    assert _problems(_schema("^[A-Z]+$", **{"$schema": draft}), "AB") == []


def test_a_subschema_that_names_its_own_draft_is_read_the_same_way() -> None:
    nested = {
        "$id": "https://example.test/path.json",
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "string",
        "pattern": "^[A-Z]+$",
    }
    schema = {"type": "object", "properties": {"path": nested}, "required": ["path"]}
    assert _problems(schema, "AB\n") != []
    assert _problems(schema, "AB") == []


# (pattern, value): each is also tried with a final newline. The verdict must be pydantic's. These are the
# constructs a text rewrite of `$` kept getting wrong: alternation, groups, comments, verbose mode, scoped flags,
# `$` inside a class or after an escape, and flags that appear only as text.
_CONSTRUCTS = [
    ("^a$|^b$", "a"),
    ("^a$|^b$", "b"),
    ("^(a$)", "a"),
    ("^(?:a$)", "a"),
    ("^(a$)+", "a"),
    ("^a$\\b", "a"),
    ("(?x)^a$ ", "a"),
    ("(?x)^a$ # end $", "a"),
    ("^a$*", "a"),
    ("^[$]a$", "$a"),
    ("^a\\$", "a$"),
    ("(?m)^a$", "a"),
    ("(?m)^a$", "b"),
    ("(?s)^a$", "a"),
    ("^(?m:a)$", "a"),
    ("^(?m:b)|a$", "a"),
    ("^\\(?m:a$", "m:a"),
    ("^[(?m)]a$", "ma"),
    ("^(?x:a)#$", "a#"),
    ("^[(?x)]#a$", "(#a"),
    ("(?x)a(?-x:#)$", "a#"),
    ("^$(?m:$)+(?m:$)+", ""),
    ("^a(?=$)", "a"),
    ("^a$(?#c)", "a"),
]


@pytest.mark.parametrize(("pattern", "value"), _CONSTRUCTS)
def test_the_gateway_reads_a_pattern_as_pydantic_does(pattern: str, value: str) -> None:
    pydantic = _pydantic(pattern)
    for candidate in (value, value + "\n", "x" + value, "\n" + value, value + "\nb"):
        expected = _expected(pattern, pydantic, candidate)
        assert (_problems(_schema(pattern), candidate) == []) is expected, (
            pattern,
            candidate,
        )


def test_a_pattern_the_rust_engine_cannot_compile_is_still_enforced_with_pythons_re(
    caplog: pytest.LogCaptureFixture,
) -> None:
    schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "pattern": "^a(?=b)"},
            "n": {"type": "integer", "minimum": 5},
        },
    }
    with caplog.at_level(logging.WARNING):
        check = ArgumentCheck()
        assert check.check("tool", schema, {"path": "ab", "n": 9}) == ()
        (bad,) = check.check("tool", schema, {"path": "zzz", "n": 9})
        assert "does not match the pattern ^a(?=b)" in bad.problem
        (low,) = check.check("tool", schema, {"path": "ab", "n": 1})
        assert low.fix == "send a number at least 5"
    assert any(r.getMessage() == "gateway.pattern_unsupported" for r in caplog.records)


def test_a_backreference_pattern_refuses_a_bad_value() -> None:
    schema = _schema("^(a)\\1$")
    assert _problems(schema, "aa") == []
    assert _problems(schema, "ab") != []


def test_only_a_pattern_neither_engine_compiles_is_not_enforced_and_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "pattern": "(unclosed"},
            "n": {"type": "integer", "minimum": 5},
        },
    }
    with caplog.at_level(logging.WARNING):
        assert ArgumentCheck().check("tool", schema, {"path": "zzz", "n": 9}) == ()
        (low,) = ArgumentCheck().check("tool", schema, {"path": "zzz", "n": 1})
    assert low.field == "n"
    assert any(r.getMessage() == "gateway.pattern_uncompilable" for r in caplog.records)


def test_unevaluated_properties_names_are_matched_with_the_same_engine() -> None:
    schema = {
        "type": "object",
        "patternProperties": {"^k$": {"type": "integer"}},
        "unevaluatedProperties": False,
    }
    check = ArgumentCheck()
    assert check.check("tool", schema, {"k": 1}) == ()
    assert check.check("tool", schema, {"k\n": 1}) != ()


@pytest.mark.parametrize(
    ("schema", "instance"),
    [
        (
            {
                "properties": {"a": {}},
                "patternProperties": {"^k[0-9]$": {}},
                "unevaluatedProperties": False,
            },
            {"a": 1, "k1": 2, "z": 3},
        ),
        (
            {
                "allOf": [{"patternProperties": {"^k": {}}}],
                "unevaluatedProperties": False,
            },
            {"k1": 1},
        ),
        (
            {
                "allOf": [{"patternProperties": {"^k": {}}}],
                "unevaluatedProperties": False,
            },
            {"z": 1},
        ),
        (
            {
                "if": {"required": ["a"]},
                "then": {"properties": {"b": {}}},
                "else": {"properties": {"c": {}}},
                "unevaluatedProperties": False,
            },
            {"a": 1, "b": 2},
        ),
        (
            {
                "if": {"required": ["a"]},
                "then": {"properties": {"b": {}}},
                "else": {"properties": {"c": {}}},
                "unevaluatedProperties": False,
            },
            {"c": 2},
        ),
        (
            {
                "dependentSchemas": {"a": {"properties": {"b": {}}}},
                "unevaluatedProperties": {"type": "integer"},
            },
            {"a": 1, "b": "x", "z": "s"},
        ),
        (
            {
                "$defs": {"d": {"properties": {"p": {}}}},
                "$ref": "#/$defs/d",
                "unevaluatedProperties": False,
            },
            {"p": 1, "q": 2},
        ),
    ],
)
def test_unevaluated_properties_agrees_with_stock_jsonschema_where_the_engines_agree(
    schema: dict[str, Any], instance: dict[str, Any]
) -> None:
    """The gateway keeps its own copy of jsonschema's evaluated-keys walk; this holds it to the original."""
    from jsonschema import Draft202012Validator

    document = {"type": "object", **schema}
    stock = Draft202012Validator(document).is_valid(instance)
    assert (ArgumentCheck().check("tool", document, instance) == ()) is stock


def test_every_pattern_the_rust_engine_compiles_is_matched_by_it_whatever_the_schema_holds() -> (
    None
):
    """A tool with many patterns, or a long one, must still refuse ``"ls\\n"``: Python's ``re`` would accept it."""
    fillers = {f"p{i}": {"type": "string", "pattern": f"^k{i}$"} for i in range(100)}
    long_alternative = "^(ls|cat)$|" + "x" * 3000
    schema = {
        "type": "object",
        "properties": {
            **fillers,
            "cmd": {"type": "string", "pattern": "^(ls|cat)$"},
            "long": {"type": "string", "pattern": long_alternative},
        },
    }
    check = ArgumentCheck()
    assert check.check("tool", schema, {"cmd": "ls"}) == ()
    assert check.check("tool", schema, {"cmd": "ls\n"}) != ()
    assert check.check("tool", schema, {"long": "ls\n"}) != ()
    assert check.check("tool", schema, {"p99": "k99\n"}) != ()


def test_a_pattern_the_rust_engine_compiles_never_reaches_pythons_re(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core.gateway import rust_patterns

    def forbidden(pattern: str) -> object:
        raise AssertionError(f"Python's re was asked for {pattern!r}")

    monkeypatch.setattr(rust_patterns, "_python", forbidden)
    schema = _schema("^(a+)+$")
    for i in range(70):  # more patterns than any per-tool bound would have allowed
        schema["properties"][f"p{i}"] = {"type": "string", "pattern": f"^k{i}$"}
    assert ArgumentCheck().check("tool", schema, {"path": "a" * 40 + "!"}) != ()


def test_the_compiled_pattern_cache_is_one_bounded_lru() -> None:
    from harness_core.gateway import rust_patterns

    assert rust_patterns._rust.cache_info().maxsize == 64  # pyright: ignore[reportPrivateUsage]


def _rss_mib() -> float:
    with open("/proc/self/statm", encoding="ascii") as statm:
        return int(statm.read().split()[1]) * 4096 / 2**20


@pytest.mark.skipif(not Path("/proc/self/statm").exists(), reason="reads /proc")
def test_many_tools_with_huge_patterns_cannot_grow_the_process_without_bound() -> None:
    """``.{N}`` compiles to about N KiB in the Rust engine; the process-wide cache keeps at most 64 of them."""
    from harness_core.gateway import rust_patterns

    check = ArgumentCheck()
    before = _rss_mib()
    for tool in range(8):
        schema = {
            "type": "object",
            "properties": {
                f"p{i}": {"type": "string", "pattern": f".{{{3000 + tool * 64 + i}}}x"}
                for i in range(64)
            },
        }
        # Every pattern is used, so every one is compiled once.
        check.check(f"tool{tool}", schema, {f"p{i}": "y" for i in range(64)})
    grown = _rss_mib() - before
    assert rust_patterns._rust.cache_info().currsize <= 64  # pyright: ignore[reportPrivateUsage]
    # 512 distinct patterns of about 3.5 MiB would be about 1.8 GiB if all were kept.
    assert grown < 700, f"RSS grew by {grown:.0f} MiB"


def test_pattern_properties_names_are_matched_with_the_same_engine() -> None:
    schema = {
        "type": "object",
        "patternProperties": {"^k[0-9]+$": {"type": "integer"}},
        "additionalProperties": False,
    }
    check = ArgumentCheck()
    assert check.check("tool", schema, {"k1": 1}) == ()
    assert check.check("tool", schema, {"k1\n": 1}) != ()
    assert check.check("tool", schema, {"k1": "x"}) != ()


def test_two_overlapping_pattern_properties_keys_both_apply() -> None:
    schema = {
        "type": "object",
        "patternProperties": {"^k$": {"type": "integer"}, "^k": {"minimum": 3}},
    }
    check = ArgumentCheck()
    assert check.check("tool", schema, {"k": 4}) == ()
    assert check.check("tool", schema, {"k": "x"}) != ()
    assert check.check("tool", schema, {"k": 1}) != ()


@pytest.mark.parametrize(
    "ref", ["#/patternProperties/^k$", "#/patternProperties/%5Ek%24"]
)
def test_a_ref_to_a_pattern_properties_key_resolves(ref: str) -> None:
    schema = {
        "type": "object",
        "patternProperties": {"^k$": {"type": "integer"}},
        "properties": {"r": {"$ref": ref}},
    }
    check = ArgumentCheck()
    assert check.check("tool", schema, {"r": 1}) == ()
    assert check.check("tool", schema, {"r": "x"}) != ()


def test_a_ref_through_defs_to_a_pattern_properties_key_resolves() -> None:
    schema = {
        "type": "object",
        "$defs": {"m": {"patternProperties": {"^k$": {"type": "integer"}}}},
        "properties": {"r": {"$ref": "#/$defs/m/patternProperties/^k$"}},
    }
    check = ArgumentCheck()
    assert check.check("tool", schema, {"r": 1}) == ()
    assert check.check("tool", schema, {"r": "x"}) != ()


def test_a_dynamic_ref_to_a_pattern_properties_key_resolves() -> None:
    schema = {
        "type": "object",
        "patternProperties": {"^k$": {"$dynamicAnchor": "K", "type": "integer"}},
        "properties": {"r": {"$dynamicRef": "#/patternProperties/^k$"}},
    }
    assert ArgumentCheck().check("tool", schema, {"r": "s"}) != ()


_BROKEN = {
    "type": "object",
    "required": ["cmd"],
    "properties": {
        "cmd": {"type": "string", "pattern": "^(ls|cat)$"},
        "n": {"type": "integer", "maximum": 10},
        "debug": {"$ref": "#/$defs/missing"},
    },
    "additionalProperties": False,
}


def test_a_schema_with_a_broken_ref_refuses_every_call_whatever_it_sends() -> None:
    """A call must not be able to skip the check by sending the key that reaches the broken ``$ref``."""
    check = ArgumentCheck()
    bad = {"cmd": "rm -rf /", "n": 999, "evil": 1}
    verdicts = [
        check.check("tool", _BROKEN, call)
        for call in (bad, {**bad, "debug": 0}, {"debug": 0}, {"cmd": "ls"}, {})
    ]
    assert all(v != () for v in verdicts)
    assert len(set(verdicts)) == 1
    (error,) = verdicts[0]
    assert error.field == ""
    assert "unresolvable reference #/$defs/missing" in error.problem
    assert "cannot be checked" in error.problem
    assert check.readable("tool", _BROKEN) is False


def test_the_refusal_reads_clearly_when_it_reaches_the_model() -> None:
    from harness_core.gateway.arguments import invalid_arguments_text

    errors = ArgumentCheck().check("tool", _BROKEN, {"cmd": "ls"})
    text = invalid_arguments_text("tool", errors)
    assert "unresolvable reference #/$defs/missing" in text
    assert "not in the arguments" in text


def test_a_very_long_reference_is_cut_in_the_refusal() -> None:
    schema = {"type": "object", "properties": {"r": {"$ref": "#/$defs/" + "x" * 500}}}
    (error,) = ArgumentCheck().check("tool", schema, {})
    assert len(error.problem) < 300 and "..." in error.problem


@pytest.mark.parametrize(
    "schema",
    [
        {
            "type": "object",
            "anyOf": [
                {"properties": {"x": {"$ref": "#/$defs/missing"}}},
                {"required": ["y"]},
            ],
        },
        {
            "type": "object",
            "if": {"required": ["a"]},
            "then": {"properties": {"b": {"$ref": "#/$defs/missing"}}},
            "unevaluatedProperties": False,
        },
        {"type": "object", "properties": {"r": {"$dynamicRef": "#nowhere"}}},
        {
            "type": "object",
            "properties": {"r": {"$ref": "https://example.invalid/schema.json"}},
        },
        {
            "type": "object",
            "$defs": {
                "d": {
                    "$id": "https://example.test/d.json",
                    "properties": {"q": {"$ref": "#/nope"}},
                }
            },
            "properties": {"r": {"$ref": "#/$defs/d"}},
        },
    ],
)
def test_every_kind_of_broken_ref_refuses_every_call_up_front(
    schema: dict[str, Any],
) -> None:
    check = ArgumentCheck()
    assert check.readable("tool", schema) is False
    refusals = {
        check.check("tool", schema, call)
        for call in ({}, {"x": 1}, {"a": 1, "b": 2}, {"y": 1}, {"r": 1}, {"zzz": 1})
    }
    assert len(refusals) == 1
    (only,) = refusals
    assert len(only) == 1 and "unresolvable reference" in only[0].problem


def test_a_ref_that_resolves_in_its_own_scope_keeps_the_schema_readable() -> None:
    schema = {
        "type": "object",
        "$defs": {
            "d": {
                "$id": "https://example.test/d.json",
                "$defs": {"leaf": {"type": "integer"}},
                "properties": {"q": {"$ref": "#/$defs/leaf"}},
            }
        },
        "properties": {"r": {"$ref": "#/$defs/d"}},
    }
    check = ArgumentCheck()
    assert check.readable("tool", schema) is True
    assert check.check("tool", schema, {"r": {"q": "x"}}) != ()
    assert check.check("tool", schema, {"r": {"q": 1}}) == ()


def test_a_schema_with_a_broken_ref_is_logged_once_with_the_tool_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        check = ArgumentCheck()
        for _ in range(3):
            check.check("my_tool", _BROKEN, {"cmd": "x"})
    lines = [r for r in caplog.records if r.getMessage() == "gateway.schema_unreadable"]
    assert len(lines) == 1 and lines[0].tool_name == "my_tool"  # pyright: ignore[reportAttributeAccessIssue]


def test_a_remote_ref_is_never_fetched() -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"type": "integer"}')

        def log_message(self, *args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/secret"
        schema = {"type": "object", "properties": {"r": {"$ref": url}}}
        check = ArgumentCheck()
        (error,) = check.check("tool", schema, {"r": "x"})
        assert url in error.problem
        assert check.readable("tool", schema) is False
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
    assert requests == []


def test_a_pattern_that_falls_back_to_pythons_re_is_logged_with_the_tool_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from harness_core.gateway import rust_patterns

    rust_patterns._python.cache_clear()  # pyright: ignore[reportPrivateUsage]
    with caplog.at_level(logging.WARNING):
        ArgumentCheck().check("my_tool", _schema("^a(?=b)"), {"path": "ab"})
    (line,) = [
        r for r in caplog.records if r.getMessage() == "gateway.pattern_unsupported"
    ]
    assert line.tool_name == "my_tool"  # pyright: ignore[reportAttributeAccessIssue]


def test_a_rust_only_pattern_is_enforced_after_many_other_patterns() -> None:
    """A pattern Python's ``re`` rejects (``\\p{L}``) must not be skipped because the schema holds many patterns."""
    fillers = {f"p{i}": {"type": "string", "pattern": f"^k{i}$"} for i in range(100)}
    schema = {
        "type": "object",
        "properties": {**fillers, "s": {"type": "string", "pattern": "^\\p{L}+$"}},
    }
    check = ArgumentCheck()
    assert check.check("tool", schema, {"s": "abc"}) == ()
    assert check.check("tool", schema, {"s": "1"}) != ()


def test_an_oversized_repeat_bound_is_not_an_exception() -> None:
    digits = "0" * 4301 + "1"
    check = ArgumentCheck()
    # Rust reads it as a repeat of one.
    assert check.check("tool", _schema(rf"^\w{{{digits}}}$"), {"path": "a"}) == ()
    assert check.check("tool", _schema(rf"^\w{{{digits}}}$"), {"path": "ab"}) != ()
    # Rust cannot compile the lookahead; Python's re raises ValueError on the digits: neither engine reads it.
    assert check.check("tool", _schema(rf"^(?=a)\w{{{digits}}}$"), {"path": "zz"}) == ()


def test_a_draft_4_id_in_a_subschema_scopes_its_references() -> None:
    schema = {
        "$schema": "http://json-schema.org/draft-04/schema#",
        "type": "object",
        "definitions": {
            "inner": {
                "id": "child.json",
                "definitions": {"leaf": {"type": "integer"}},
                "properties": {"x": {"$ref": "#/definitions/leaf"}},
            }
        },
        "properties": {"y": {"$ref": "#/definitions/inner"}},
    }
    check = ArgumentCheck()
    assert check.readable("tool", schema) is True
    assert check.check("tool", schema, {"y": {"x": 1}}) == ()
    assert check.check("tool", schema, {"y": {"x": "s"}}) != ()


def test_a_property_called_dollar_id_is_a_name_not_a_resource() -> None:
    schema = {
        "type": "object",
        "properties": {"$id": {"type": "string"}, "name": {"type": "string"}},
        "required": ["name"],
        "$defs": {"$id": {"type": "integer"}},
        "x-meta": {"$id": 7},
    }
    check = ArgumentCheck()
    assert check.readable("tool", schema) is True
    assert check.check("tool", schema, {"name": "a", "$id": "x"}) == ()
    assert check.check("tool", schema, {"name": 1}) != ()


@pytest.mark.parametrize(
    "schema",
    [
        {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "$id": "#foo",
            "type": "object",
            "definitions": {"c": {"type": "integer"}},
            "properties": {"x": {"$ref": "#/definitions/c"}},
        },
        {
            "$schema": "http://json-schema.org/draft-04/schema#",
            "id": "http://example.test/root.json",
            "type": "object",
            "definitions": {"c": {"type": "integer"}},
            "properties": {"x": {"$ref": "#/definitions/c"}},
        },
        {
            "type": "object",
            "x-doc": {"$ref": "#/nowhere"},
            "properties": {"x": {"type": "integer"}},
        },
        {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "type": "object",
            "properties": {"x": {"type": "integer"}},
            "$dynamicRef": "#nowhere",
        },
        {
            "type": "object",
            "$defs": {"c": {"$anchor": "leaf", "type": "integer"}},
            "properties": {"x": {"$ref": "#leaf"}},
        },
    ],
)
def test_a_schema_that_validates_in_stock_jsonschema_is_not_refused_by_the_readability_walk(
    schema: dict[str, Any],
) -> None:
    check = ArgumentCheck()
    assert check.readable("tool", schema) is True
    assert check.check("tool", schema, {"x": 1}) == ()
    assert check.check("tool", schema, {"x": "s"}) != ()


def test_a_ref_into_data_that_holds_a_broken_ref_is_found_up_front() -> None:
    schema = {
        "type": "object",
        "examples": [{"$ref": "#/nowhere"}],
        "additionalProperties": {"$ref": "#/examples/0"},
    }
    check = ArgumentCheck()
    assert check.readable("tool", schema) is False
    assert {check.check("tool", schema, call) for call in ({}, {"a": 1})} == {
        check.check("tool", schema, {})
    }


def test_a_ref_to_something_that_is_not_a_schema_refuses_the_call_that_reaches_it() -> (
    None
):
    schema = {
        "type": "object",
        "properties": {"r": {"$ref": "#/required"}},
        "required": ["r"],
    }
    check = ArgumentCheck()
    (error,) = check.check("tool", schema, {"r": 1})
    assert "not a schema" in error.problem
    assert (
        check.readable("tool", schema) is True
    )  # the schema is not marked broken by one call


def test_a_failure_of_the_readability_walk_is_refused_logged_once_and_not_retried(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from harness_core.gateway import arguments

    calls: list[str] = []

    def broken(root: object, resolver: object) -> str | None:
        calls.append("walk")
        raise RuntimeError("boom")

    monkeypatch.setattr(arguments, "_unresolved_ref", broken)
    check = ArgumentCheck()
    schema = {"type": "object", "properties": {"x": {"type": "integer"}}}
    with caplog.at_level(logging.WARNING):
        verdicts = {
            check.check("tool", schema, call) for call in ({}, {"x": 1}, {"x": "s"})
        }
    assert len(verdicts) == 1
    (only,) = verdicts
    assert len(only) == 1 and "could not be analysed" in only[0].problem
    assert calls == ["walk"]
    lines = [r for r in caplog.records if r.getMessage() == "gateway.schema_unreadable"]
    assert len(lines) == 1 and lines[0].reason == "internal_error"  # pyright: ignore[reportAttributeAccessIssue]


@pytest.mark.parametrize("pattern", ["^a$", "^a\\\\Z", "^[a-z]+$", "(^a$|b)"])
def test_a_message_shows_the_authors_pattern_untouched(pattern: str) -> None:
    (problem,) = ArgumentCheck().check("tool", _schema(pattern), {"path": "!"})
    assert f"pattern {pattern}" in problem.problem
    assert f"matching {pattern}" in problem.fix


def test_a_message_that_quotes_a_pattern_inside_another_keyword_shows_the_authors_too() -> (
    None
):
    schema = {
        "type": "object",
        "properties": {"path": {"not": {"pattern": "^b$"}}},
        "required": ["path"],
    }
    (problem,) = ArgumentCheck().check("tool", schema, {"path": "b"})
    assert "^b$" in problem.problem


def test_a_schema_form_dependency_is_read_as_a_subschema() -> None:
    """Draft-07 ``dependencies`` maps a property name to a subschema or to a list of names."""
    schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "dependencies": {
            "const": {
                "properties": {"path": {"type": "string", "pattern": "^[A-Z]+$"}}
            },
            "other": ["path"],
        },
    }
    check = ArgumentCheck()
    assert check.check("tool", schema, {"const": True, "path": "AB"}) == ()
    assert check.check("tool", schema, {"const": True, "path": "AB\n"}) != ()
    assert check.check("tool", schema, {"other": 1}) != ()
    assert check.check("tool", schema, {"other": 1, "path": "x"}) == ()


def test_a_schema_form_dependent_schemas_entry_is_read_as_a_subschema() -> None:
    schema = {
        "type": "object",
        "dependentSchemas": {
            "const": {"properties": {"path": {"type": "string", "pattern": "^[A-Z]+$"}}}
        },
    }
    check = ArgumentCheck()
    assert check.check("tool", schema, {"const": 1, "path": "AB"}) == ()
    assert check.check("tool", schema, {"const": 1, "path": "AB\n"}) != ()


# A Hypothesis comparison, gateway against pydantic-core: random patterns built from the pieces that made
# earlier readings of `$` go wrong, each value tried with and without a final newline.
_LITERALS = [
    "a",
    "b",
    "#",
    " ",
    "\\$",
    "\\\\",
    "\\]",
    "\\n",
    "\\b",
    "é",
    ".",
]
_CLASSES = ["[a$]", "[^]a$]", "[]$]", "[\\]$]", "[^\\n]", "[$-a]", "[(?m)]", "[#]"]
_ATOMS = st.sampled_from([*_LITERALS, *_CLASSES, "$", "$", "^", "(?#c$)"])
_GROUPS = st.tuples(
    st.sampled_from(["(", "(?:", "(?s:", "(?i:", "(?-m:", "(?m:", "(?x:", "(?P<g>"]),
    st.lists(_ATOMS, min_size=1, max_size=4).map("".join),
).map(lambda t: t[0] + t[1] + ")")
_ALTS = st.tuples(
    st.lists(_ATOMS, min_size=1, max_size=3).map("".join),
    st.lists(_ATOMS, min_size=1, max_size=3).map("".join),
).map(lambda t: t[0] + "|" + t[1])
_QUANT = st.sampled_from(["", "", "", "*", "+", "?", "{2}", "*?", "{0,1}"])
_PIECE = st.tuples(st.one_of(_ATOMS, _GROUPS, _ALTS), _QUANT).map("".join)
_PATTERN = st.tuples(
    st.sampled_from(["", "", "^", "(?x)", "(?s)", "(?i)", "(?m)"]),
    st.lists(_PIECE, min_size=1, max_size=5).map("".join),
).map("".join)
_VALUE = st.lists(
    st.sampled_from(["a", "b", "$", "\\", "]", "#", " ", "\n", "é", "m", ":"]),
    max_size=5,
).map("".join)


@settings(
    max_examples=150,
    derandomize=True,
    deadline=None,
    database=None,
    suppress_health_check=list(HealthCheck),
)
@given(_PATTERN, st.lists(_VALUE, min_size=1, max_size=5))
def test_fuzz_the_gateway_agrees_with_pydantic_on_every_pattern(
    pattern: str, values: list[str]
) -> None:
    pydantic = _pydantic(pattern)
    if pydantic is None:
        return  # Rust has no such construct (Python's re is the fallback, covered above)
    schema = _schema(pattern)
    names = {
        "type": "object",
        "patternProperties": {pattern: {"type": "integer"}},
        "additionalProperties": False,
    }
    for value in [*values, *(v + "\n" for v in values)]:
        expected = _pydantic_accepts(pydantic, value)
        got = ArgumentCheck().check("tool", schema, {"path": value}) == ()
        assert got is expected, (pattern, value)
        # As a property name: matching names must hold an integer, others are not allowed.
        named = ArgumentCheck().check("tool", names, {value: 1}) == ()
        assert named is expected, (pattern, value)
