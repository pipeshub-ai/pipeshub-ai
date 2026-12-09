"""G-148: the gateway matches a tool schema's regexes with the engine pydantic uses, so its verdict is the models'.

Python's ``re`` and the Rust ``regex`` crate behind pydantic-core read some patterns differently (``$`` also
matches before a final newline in Python only), so ``"/cache\\n"`` passed ``^/[^ ]+$`` at the Tool Gateway and was
then refused by the pydantic and zod models that parse the same document. The schema is not rewritten: ``pattern``,
``patternProperties`` and ``additionalProperties`` use pydantic-core's own matcher, and ``$ref`` resolves as in
stock ``jsonschema``.
"""

from __future__ import annotations

import copy
import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from pydantic_core import SchemaValidator, core_schema

from harness_core.gateway.arguments import ArgumentCheck, FieldError, SchemaRefusal

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping


@pytest.fixture(autouse=True)
def _fresh_pattern_caches() -> Iterator[None]:
    """Reset the process-wide pattern cache, the kept decisions about schemas and the once-only log sets around every
    test, so one test's compiled patterns (or a large one from the memory test) never decide what another sees."""
    from harness_core.gateway import arguments, rust_patterns

    def reset() -> None:
        rust_patterns._cache.clear()  # pyright: ignore[reportPrivateUsage]
        rust_patterns._logged.clear()  # pyright: ignore[reportPrivateUsage]
        arguments._reported.clear()  # pyright: ignore[reportPrivateUsage]
        arguments._shared.clear()  # pyright: ignore[reportPrivateUsage]

    reset()
    yield
    reset()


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


def test_a_pattern_neither_engine_compiles_refuses_the_tool_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "pattern": "(unclosed"},
            "n": {"type": "integer", "minimum": 5},
        },
    }
    check = ArgumentCheck()
    with caplog.at_level(logging.WARNING):
        verdicts = {
            check.check("tool", schema, call) for call in ({"n": 9}, {"path": "z"}, {})
        }
    (only,) = verdicts
    assert len(only) == 1 and "not a valid regular expression" in only[0].problem
    lines = [r for r in caplog.records if r.getMessage() == "gateway.schema_unreadable"]
    assert len(lines) == 1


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


def test_a_pattern_the_rust_engine_compiles_never_reaches_pythons_re() -> None:
    from pydantic_core import SchemaValidator

    from harness_core.gateway import rust_patterns

    schema = _schema("^(a+)+$")
    for i in range(70):  # more patterns than any count bound would have allowed
        schema["properties"][f"p{i}"] = {"type": "string", "pattern": f"^k{i}$"}
    assert ArgumentCheck().check("tool", schema, {"path": "a" * 40 + "!"}) != ()
    assert isinstance(rust_patterns._program("^(a+)+$"), SchemaValidator)  # pyright: ignore[reportPrivateUsage]


def _fixed_weight(monkeypatch: pytest.MonkeyPatch, mib: float) -> None:
    """Charge every pattern ``mib``, whatever it is: for tests of how the cache treats weights, not of the weights."""
    from harness_core.gateway import rust_patterns

    monkeypatch.setattr(rust_patterns, "weight_mib", lambda _pattern: mib)


def _compile_counter(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from harness_core.gateway import rust_patterns

    compiled: list[str] = []
    real = rust_patterns._compile  # pyright: ignore[reportPrivateUsage]

    def counted(pattern: str) -> object:
        compiled.append(pattern)
        return real(pattern)

    monkeypatch.setattr(rust_patterns, "_compile", counted)
    return compiled


@pytest.fixture
def counting_compiles(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    _fixed_weight(monkeypatch, 3.3)  # a heavy pattern each
    return _compile_counter(monkeypatch)


def test_a_steady_set_of_patterns_across_many_tools_compiles_once(
    counting_compiles: list[str],
) -> None:
    """13 tools with 5 patterns each, called round-robin: the 65 live patterns all stay cached."""
    from harness_core.gateway import rust_patterns

    check = ArgumentCheck()
    tools = {
        f"tool{t}": {
            "type": "object",
            "properties": {
                f"f{i}": {
                    "type": "string",
                    "pattern": rf"^[\w.-]{{1,{100 + t * 5 + i}}}$",
                }
                for i in range(5)
            },
        }
        for t in range(13)
    }
    arguments = {f"f{i}": "ok" for i in range(5)}
    for _ in range(4):
        for name, schema in tools.items():
            assert check.check(name, schema, arguments) == ()
    assert len(counting_compiles) == 65
    cache = rust_patterns._cache  # pyright: ignore[reportPrivateUsage]
    assert cache.misses == 65 and cache.hits >= 65 * 3


def test_one_call_compiles_each_pattern_once_however_many_items_it_checks(
    counting_compiles: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ``anyOf`` of 65 patterns over 100 array items is 6500 matches: it must be 65 compiles, even when the shared
    cache is too small to keep them."""
    from harness_core.gateway import rust_patterns

    monkeypatch.setattr(rust_patterns._cache, "_protected_cap", 0.01)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(rust_patterns._cache, "_budget", 0.01)  # pyright: ignore[reportPrivateUsage]
    schema = {
        "type": "array",
        "items": {
            "anyOf": [{"type": "string", "pattern": f"^k{i}$"} for i in range(65)]
        },
    }
    document = {"type": "object", "properties": {"xs": schema}}
    check = ArgumentCheck()
    check.check(
        "tool", document, {}
    )  # the first call reads the schema, which compiles each pattern once
    counting_compiles.clear()
    assert check.check("tool", document, {"xs": ["nope"] * 100}) != ()
    # at most once each (the one program the tiny cache still holds is a hit), never once per item
    assert 60 <= len(counting_compiles) <= 65


def test_the_cache_is_bounded_by_the_charged_size_not_by_the_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core.gateway import rust_patterns

    cache = rust_patterns._cache  # pyright: ignore[reportPrivateUsage]
    _fixed_weight(monkeypatch, 16.0)
    for i in range(80):
        rust_patterns.matches(f"^k{i}$", "k")
    budget = rust_patterns._CACHE_BUDGET_MIB  # pyright: ignore[reportPrivateUsage]
    assert cache.held_mib <= budget
    assert len(cache) <= budget / 16.0 + 1
    cache.clear()
    for i in range(2000):  # ordinary patterns, at what they really weigh
        monkeypatch.undo()
        rust_patterns.matches(f"^k{i}$", "k")
    assert len(cache) == 2000  # cheap patterns from many tools all stay


def test_the_number_of_entries_is_bounded_too(monkeypatch: pytest.MonkeyPatch) -> None:
    from harness_core.gateway import rust_patterns

    cache = rust_patterns._cache  # pyright: ignore[reportPrivateUsage]
    limit = rust_patterns._MAX_ENTRIES  # pyright: ignore[reportPrivateUsage]
    for i in range(limit + 300):
        rust_patterns.matches(f"^e{i}$", "e")
    assert len(cache) <= limit
    assert cache.held_mib <= rust_patterns._CACHE_BUDGET_MIB  # pyright: ignore[reportPrivateUsage]


def test_a_protected_entry_that_no_longer_fits_is_demoted_not_evicted(
    counting_compiles: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A segmented LRU demotes: the entry pushed out of the protected segment goes to probation and is still there."""
    from harness_core.gateway import rust_patterns

    _fixed_weight(monkeypatch, 1.0)
    cache = rust_patterns._SizedCache(4.0, 100)  # pyright: ignore[reportPrivateUsage]
    for name in "abc":  # fill the protected segment (3 MiB of 4)
        cache.get(f"^{name}$")
    cache.get("^d$")  # no room: probation
    cache.get(
        "^d$"
    )  # used again: promoted, so the least recent protected entry is pushed out
    counting_compiles.clear()
    for name in "abcd":
        cache.get(f"^{name}$")
    assert counting_compiles == [], "an entry was evicted that should have been demoted"
    assert cache.held_mib <= 4.0


def test_a_working_set_a_little_over_the_budget_still_mostly_hits(
    counting_compiles: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain LRU hits 0% on a cycle just past its budget; this cache keeps most of its budget's worth hot."""
    from harness_core.gateway import rust_patterns

    _fixed_weight(monkeypatch, 8.0)  # 512 MiB holds 64 of 80
    cache = rust_patterns._cache  # pyright: ignore[reportPrivateUsage]
    patterns = [f"^k{i}$" for i in range(80)]
    for _ in range(2):  # warm-up
        for pattern in patterns:
            rust_patterns.matches(pattern, "k")
    cache.hits = cache.misses = 0
    for _ in range(4):
        for pattern in patterns:
            rust_patterns.matches(pattern, "k")
    rate = cache.hits / (cache.hits + cache.misses)
    assert rate >= 0.5, (
        f"hit rate {rate:.2f} on a working set of 80 patterns in a budget of 64"
    )


def _rss_mib() -> float:
    with open("/proc/self/statm", encoding="ascii") as statm:
        return int(statm.read().split()[1]) * 4096 / 2**20


@pytest.mark.skipif(not Path("/proc/self/statm").exists(), reason="reads /proc")
def test_many_tools_with_huge_patterns_cannot_grow_the_process_without_bound() -> None:
    """``.{N}`` compiles to about N KiB in the Rust engine; the cache's estimated budget keeps that bounded."""
    from harness_core.gateway import rust_patterns

    rust_patterns._cache.clear()  # pyright: ignore[reportPrivateUsage]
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
    # 512 distinct patterns kept would be about 1.8 GiB.
    assert grown < 1100, f"RSS grew by {grown:.0f} MiB"


@pytest.mark.skipif(not Path("/proc/self/statm").exists(), reason="reads /proc")
def test_memory_stays_bounded_after_a_churn_of_heavy_tools() -> None:
    """24 tools of 25 distinct large patterns, matched in turn: 600 programs of 14 MiB are far more than the budget,
    so evictions free memory continuously. What a program is charged does not depend on what that does to the
    resident size (it read zero after a churn, and the process grew to 3 GiB on a budget of 512 MiB)."""
    from harness_core.gateway import rust_patterns

    check = ArgumentCheck()
    before = _rss_mib()
    for tool in range(24):
        schema = {
            "type": "object",
            "properties": {
                f"f{i}": {"type": "string", "pattern": f"^w{tool}x{i}$|.{{10400}}"}
                for i in range(25)
            },
        }
        check.check(f"tool{tool}", schema, {f"f{i}": "x" * 300 for i in range(25)})
    cache = rust_patterns._cache  # pyright: ignore[reportPrivateUsage]
    assert cache.held_mib <= rust_patterns._CACHE_BUDGET_MIB  # pyright: ignore[reportPrivateUsage]
    grown = _rss_mib() - before
    # The budget, pydantic-core's own cache of recent programs and the allocator's slack; not 3 GiB.
    assert grown < 1700, f"RSS grew by {grown:.0f} MiB"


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


def test_a_pattern_that_falls_back_to_pythons_re_is_logged_once_with_the_tool_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from harness_core.gateway import rust_patterns

    rust_patterns._cache.clear()  # pyright: ignore[reportPrivateUsage]
    rust_patterns._logged.clear()  # pyright: ignore[reportPrivateUsage]
    check = ArgumentCheck()
    with caplog.at_level(logging.WARNING):
        check.check("my_tool", _schema("^a(?=b)"), {"path": "ab"})
        rust_patterns._cache.clear()  # pyright: ignore[reportPrivateUsage]  # a miss compiles it again
        check.check("my_tool", _schema("^a(?=b)"), {"path": "ab"})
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
    (refusal,) = ArgumentCheck().check(
        "tool", _schema(rf"^(?=a)\w{{{digits}}}$"), {"path": "zz"}
    )
    assert "not a valid regular expression" in refusal.problem


@pytest.mark.parametrize(
    "pattern",
    [
        r"^(?:/[\w.-]{1,255}){1,32}$",  # a path
        r"^\w{1,5000}$",
        r"^[\w .'-]{1,2000}$",
        r"^\p{L}{1,20000}$",  # Python's re does not read \p at all
        r"^(ls|cat)$|.{20000}",
    ],
)
def test_a_pattern_too_large_for_the_rust_engine_refuses_the_tool_not_a_python_fallback(
    pattern: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Python's ``re`` would take ``"bob\\n"``, ``"123"`` for ``\\p{L}`` and unbounded backtracking: refuse instead."""
    check = ArgumentCheck()
    schema = _schema(pattern)
    with caplog.at_level(logging.WARNING):
        verdicts = {
            check.check("tool", schema, call)
            for call in ({"path": "bob"}, {"path": "bob\n"}, {"path": "123"})
        }
    (only,) = verdicts
    assert len(only) == 1 and "pattern too large" in only[0].problem
    lines = [r for r in caplog.records if r.getMessage() == "gateway.schema_unreadable"]
    assert len(lines) == 1 and "pattern too large" in lines[0].reason  # pyright: ignore[reportAttributeAccessIssue]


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


def test_a_ref_to_something_that_is_not_a_schema_is_decided_for_the_schema_not_the_call() -> (
    None
):
    schema = {
        "type": "object",
        "properties": {
            "cmd": {"type": "string", "pattern": "^ls$"},
            "d": {"$ref": "#/required"},
        },
        "required": ["cmd"],
    }
    check = ArgumentCheck()
    verdicts = {
        check.check("tool", schema, call)
        for call in ({"cmd": "ls"}, {"cmd": "ls", "d": 1}, {})
    }
    (only,) = verdicts
    assert (
        len(only) == 1 and "points at something that is not a schema" in only[0].problem
    )


@pytest.mark.parametrize("list_first", [True, False])
def test_draft_7_dependencies_with_a_list_and_a_schema_are_walked_in_either_order(
    list_first: bool,
) -> None:
    entries = {"a": ["b"], "b": {"properties": {"c": {"$ref": "#/definitions/nope"}}}}
    dependencies = entries if list_first else dict(reversed(list(entries.items())))
    schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "dependencies": dependencies,
    }
    check = ArgumentCheck()
    verdicts = {
        check.check("tool", schema, call) for call in ({"b": 1}, {"b": 1, "c": 1}, {})
    }
    (only,) = verdicts
    assert (
        len(only) == 1
        and "unresolvable reference #/definitions/nope" in only[0].problem
    )


_DYNAMIC = {
    "$id": "http://x/root",
    "type": "object",
    "properties": {"a": {"$ref": "http://x/B"}, "c": {"$ref": "http://x/C"}},
    "$defs": {
        "B": {
            "$id": "http://x/B",
            "$dynamicAnchor": "node",
            "type": "object",
            "properties": {"kid": {"$dynamicRef": "#node"}},
        },
        "C": {
            "$id": "http://x/C",
            "$ref": "http://x/B",
            "$defs": {
                "n": {
                    "$dynamicAnchor": "node",
                    "type": "object",
                    "properties": {"z": {"$ref": "#/$defs/only"}},
                },
                "only": {"type": "integer"},
            },
        },
    },
}


def test_a_refusal_only_a_call_can_show_is_remembered_so_the_outcome_never_depends_on_the_call(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A dynamic reference resolves differently on one path: the first call that reaches it shows the schema cannot
    be read, and every later call to the tool is refused, with a reason that is true."""
    check = ArgumentCheck()
    with caplog.at_level(logging.WARNING):
        first = check.check("tool", _DYNAMIC, {"a": {"kid": {}}})
        reaching = check.check("tool", _DYNAMIC, {"c": {"kid": {"z": 1}}})
        after = check.check("tool", _DYNAMIC, {"a": {"kid": {}}})
    # Whether the up-front walk or the first call that reaches the path finds it depends on traversal order; either
    # way there is one verdict: no later call is accepted.
    assert first in ((), reaching)
    assert len(reaching) == 1
    assert (
        "unresolvable reference" in reaching[0].problem
        or "cannot be resolved on this path" in reaching[0].problem
    )
    assert after == reaching
    assert check.readable("tool", _DYNAMIC) is False
    lines = [r for r in caplog.records if r.getMessage() == "gateway.schema_unreadable"]
    assert len(lines) == 1


def test_a_failure_of_the_readability_walk_is_refused_logged_once_and_not_retried(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from harness_core.gateway import arguments

    calls: list[str] = []

    def broken(root: object, resolver: object, patterns: object = None) -> str | None:
        calls.append("walk")
        raise RuntimeError("boom")

    monkeypatch.setattr(arguments, "_unreadable_reference", broken)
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
    assert len(lines) == 1


@pytest.mark.parametrize(
    ("schema", "why"),
    [
        ({"$ref": "#", "type": "object"}, "leads back to itself"),
        (
            {
                "type": "object",
                "properties": {"x": {"$ref": "#/$defs/a"}},
                "$defs": {"a": {"$ref": "#/$defs/b"}, "b": {"$ref": "#/$defs/a"}},
            },
            "leads back to itself",
        ),
    ],
)
def test_a_reference_cycle_refuses_the_tool_up_front_instead_of_failing_every_call(
    schema: dict[str, Any], why: str
) -> None:
    check = ArgumentCheck()
    verdicts = {check.check("tool", schema, call) for call in ({}, {"x": 1}, {"y": 1})}
    (only,) = verdicts
    assert len(only) == 1 and why in only[0].problem


def test_a_schema_nested_too_deeply_to_read_is_refused_once_and_not_recompiled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from harness_core.gateway import arguments

    deep: dict[str, Any] = {"type": "object"}
    cursor = deep
    for _ in range(300):
        cursor["properties"] = {"p": {"type": "object"}}
        cursor = cursor["properties"]["p"]
    builds: list[int] = []
    real = cast("Any", arguments.ArgumentCheck._compile)  # pyright: ignore[reportPrivateUsage]

    def counted(schema: dict[str, object]) -> object:
        builds.append(1)
        return real(schema)

    monkeypatch.setattr(arguments.ArgumentCheck, "_compile", staticmethod(counted))
    check = ArgumentCheck()
    verdicts = {check.check("tool", deep, call) for call in ({}, {"p": {}}, {})}
    (only,) = verdicts
    assert len(only) == 1 and "nested too deeply" in only[0].problem
    assert builds == [1]


def test_arguments_nested_too_deeply_are_refused_for_that_call_only() -> None:
    schema = {
        "$defs": {"n": {"type": "object", "properties": {"k": {"$ref": "#/$defs/n"}}}},
        "$ref": "#/$defs/n",
    }
    nested: dict[str, Any] = {}
    cursor = nested
    for _ in range(5000):
        cursor["k"] = {}
        cursor = cursor["k"]
    check = ArgumentCheck()
    (error,) = check.check("tool", schema, nested)
    assert "nested too deeply" in error.problem
    assert (
        check.check("tool", schema, {"k": {}}) == ()
    )  # a caller cannot mark a tool broken by nesting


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


def test_a_long_chain_of_valid_references_does_not_use_up_the_call_stack() -> None:
    """1500 definitions each referring to the next are valid data: the tool stays readable and checked."""
    length = 1500
    defs: dict[str, Any] = {
        f"d{i}": {"$ref": f"#/$defs/d{i + 1}"} for i in range(length)
    }
    defs[f"d{length}"] = {"type": "integer"}
    schema = {"type": "object", "properties": {"x": {"type": "integer"}}, "$defs": defs}
    check = ArgumentCheck()
    assert check.readable("tool", schema) is True
    assert check.check("tool", schema, {"x": 1}) == ()
    assert check.check("tool", schema, {"x": "s"}) != ()


def test_a_child_of_a_draft_7_root_ignores_a_dynamic_ref_it_does_not_have() -> None:
    schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "properties": {"x": {"type": "integer", "$dynamicRef": "#nowhere"}},
    }
    check = ArgumentCheck()
    assert check.check("tool", schema, {"x": 1}) == ()
    assert check.check("tool", schema, {"x": "s"}) != ()


def test_a_sweep_of_unknown_keys_over_many_pattern_properties_compiles_each_pattern_once(
    counting_compiles: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness_core.gateway import rust_patterns

    monkeypatch.setattr(rust_patterns._cache, "_protected_cap", 0.01)  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(rust_patterns._cache, "_budget", 0.01)  # pyright: ignore[reportPrivateUsage]
    schema = {
        "type": "object",
        "patternProperties": {f"^k{i}$": {"type": "integer"} for i in range(65)},
        "additionalProperties": False,
    }
    check = ArgumentCheck()
    check.check("tool", schema, {})  # reads the schema
    counting_compiles.clear()
    assert check.check("tool", schema, {f"u{i}": 1 for i in range(65)}) != ()
    assert 60 <= len(counting_compiles) <= 65


def test_a_pattern_in_a_resolved_reference_target_is_checked_up_front() -> None:
    schema = {
        "type": "object",
        "examples": [{"type": "string", "pattern": "(unclosed"}],
        "properties": {"x": {"$ref": "#/examples/0"}},
    }
    check = ArgumentCheck()
    verdicts = {check.check("tool", schema, call) for call in ({}, {"x": "a"}, {})}
    (only,) = verdicts
    assert len(only) == 1 and "not a valid regular expression" in only[0].problem


def test_a_pattern_in_an_annotation_nothing_uses_is_not_read_as_a_schema() -> None:
    schema = {
        "type": "object",
        "x-doc": {"pattern": "(unclosed"},
        "properties": {"a": {"type": "integer"}},
        "examples": [{"pattern": "(unclosed"}],
    }
    check = ArgumentCheck()
    assert check.readable("tool", schema) is True
    assert check.check("tool", schema, {"a": 1}) == ()
    assert check.check("tool", schema, {"a": "s"}) != ()


def test_a_pattern_beside_a_draft_7_ref_is_ignored_like_the_ref_siblings() -> None:
    schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "definitions": {"s": {"type": "object"}},
        "$ref": "#/definitions/s",
        "pattern": "(unclosed",
    }
    assert ArgumentCheck().readable("tool", schema) is True


def test_a_long_run_of_references_is_read_once_not_once_per_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from referencing import _core

    lookups: list[str] = []
    real = _core.Resolver.lookup

    def counted(self: object, ref: str) -> object:
        lookups.append(ref)
        return real(cast("Any", self), ref)

    monkeypatch.setattr(_core.Resolver, "lookup", counted)
    length = 800
    defs: dict[str, Any] = {"d0": {"type": "integer"}}
    for i in range(
        1, length + 1
    ):  # terminal first, so a recursive walk would stay shallow
        defs[f"d{i}"] = {"$ref": f"#/$defs/d{i - 1}"}
    schema = {
        "type": "object",
        "properties": {"x": {"$ref": f"#/$defs/d{length}"}},
        "$defs": defs,
    }
    assert ArgumentCheck().readable("tool", schema) is True
    ours = [ref for ref in lookups if ref.startswith("#/$defs/d")]
    assert len(ours) < 10 * length, f"{len(ours)} lookups for {length} links"


def test_a_2020_12_reference_into_a_draft_7_resource_is_walked_as_2020_12_too() -> None:
    """The draft-07 view of ``x`` ignores ``dependentSchemas``; the 2020-12 view that validation uses does not."""
    schema = {
        "type": "object",
        "properties": {"a": {"$ref": "#/$defs/d7/definitions/x"}},
        "$defs": {
            "d7": {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "definitions": {
                    "x": {"dependentSchemas": {"trigger": {"$ref": "#/$defs/missing"}}}
                },
            }
        },
    }
    check = ArgumentCheck()
    assert check.readable("tool", schema) is False
    verdicts = {
        check.check("tool", schema, call) for call in ({}, {"a": {"trigger": 1}})
    }
    (only,) = verdicts
    assert (
        len(only) == 1 and "unresolvable reference #/$defs/missing" in only[0].problem
    )


def _heavy_tools(count: int, widest: int) -> dict[str, dict[str, Any]]:
    """``count`` tools of five Unicode-class patterns each, every pattern distinct, none wider than ``widest``."""
    return {
        f"tool{t}": {
            "type": "object",
            "properties": {
                f"f{i}": {
                    "type": "string",
                    "pattern": rf"^[\w.-]{{1,{widest - (t * 5 + i) % 8}}}$|t{t}f{i}",
                }
                for i in range(5)
            },
        }
        for t in range(count)
    }


@pytest.mark.parametrize(("live", "widest"), [(75, 64), (150, 32)])
def test_heavy_patterns_from_many_tools_cost_no_compile_once_warm(
    live: int, widest: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run model: every run makes a new ``ArgumentCheck`` and calls each tool once. With 75 (and 150) heavy
    patterns that together fit the budget, no call after the first run compiles a pattern or reads a schema again
    (a compile of one of these is about 10 ms of event-loop time on a busy host, which is what warm means here)."""
    from harness_core.gateway import rust_patterns

    compiled = _compile_counter(monkeypatch)
    tools = _heavy_tools(live // 5, widest)
    charged = sum(
        rust_patterns.weight_mib(p["pattern"])
        for schema in tools.values()
        for p in schema["properties"].values()
    )
    assert charged < rust_patterns._CACHE_BUDGET_MIB  # pyright: ignore[reportPrivateUsage]
    arguments = {f"f{i}": "ok" for i in range(5)}
    for run in range(4):
        check = ArgumentCheck()
        for name, schema in tools.items():
            assert check.check(name, schema, arguments) == ()
        if run == 0:
            assert len(compiled) == live
            compiled.clear()
    assert compiled == []
    cache = rust_patterns._cache  # pyright: ignore[reportPrivateUsage]
    assert cache.misses == live  # one compile each, ever


def test_a_working_set_of_heavy_patterns_over_the_budget_still_mostly_hits_run_after_run() -> (
    None
):
    """75 patterns of 10 MiB each is 760 MiB charged: more than the budget holds. A run that touches them all in
    turn must still find most of them, which a plain LRU would not (it would miss every one, every run)."""
    from harness_core.gateway import rust_patterns

    tools = _heavy_tools(15, 128)
    charged = sum(
        rust_patterns.weight_mib(p["pattern"])
        for schema in tools.values()
        for p in schema["properties"].values()
    )
    assert charged > rust_patterns._CACHE_BUDGET_MIB  # pyright: ignore[reportPrivateUsage]
    arguments = {f"f{i}": "ok" for i in range(5)}
    for _ in range(2):
        check = ArgumentCheck()
        for name, schema in tools.items():
            assert check.check(name, schema, arguments) == ()
    cache = rust_patterns._cache  # pyright: ignore[reportPrivateUsage]
    cache.hits = cache.misses = 0
    for _ in range(3):
        check = ArgumentCheck()
        for name, schema in tools.items():
            assert check.check(name, schema, arguments) == ()
    assert cache.hits / (cache.hits + cache.misses) >= 0.5


def _outweighing_tool(count: int = 150) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            f"f{i}": {"type": "string", "pattern": f"^k{i}$|.{{{10000 + i}}}"}
            for i in range(count)
        },
    }


def test_one_tool_whose_own_patterns_outweigh_the_cache_is_refused_up_front(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """150 large patterns in one schema would be compiled again on every call: refuse the tool instead."""
    compiled = _compile_counter(monkeypatch)
    schema = _outweighing_tool()
    check = ArgumentCheck()
    (error,) = check.check("tool", schema, {})
    assert "too many large patterns" in error.problem
    found = len(compiled)
    assert found < 150  # it stopped as soon as the total was past the budget
    assert check.check("tool", schema, {"f1": "x"}) == (error,)
    assert len(compiled) == found  # and later calls compile nothing
    assert ArgumentCheck().check("other", schema, {}) == (
        error,
    )  # a new run is told the same, without reading it again
    assert len(compiled) == found


def test_the_refusal_for_too_many_large_patterns_does_not_depend_on_anything_else_the_process_does() -> (
    None
):
    """The cost of a pattern is a function of the pattern: another thread allocating, or a churn of other tools
    before it, changes neither the verdict on a tool nor the weight of a pattern."""
    import threading

    from harness_core.gateway import arguments as gateway_arguments
    from harness_core.gateway import rust_patterns

    weights = [rust_patterns.weight_mib(f"^k{i}$|.{{{10000 + i}}}") for i in range(150)]
    verdicts = [ArgumentCheck().check("tool", _outweighing_tool(), {})]
    stop = threading.Event()

    def allocate() -> None:
        while not stop.is_set():
            keep = [bytes(2 << 20) for _ in range(32)]
            del keep

    hog = threading.Thread(target=allocate, daemon=True)
    hog.start()
    try:
        rust_patterns._cache.clear()  # pyright: ignore[reportPrivateUsage]
        gateway_arguments._shared.clear()  # pyright: ignore[reportPrivateUsage]
        verdicts.append(ArgumentCheck().check("tool", _outweighing_tool(), {}))
        cheap = {
            "type": "object",
            "properties": {
                f"f{i}": {"type": "string", "pattern": rf"^c{i}[a-z]+$"}
                for i in range(200)
            },
        }
        busy_verdict = ArgumentCheck().check(
            "cheap", cheap, {f"f{i}": f"c{i}ab" for i in range(200)}
        )
    finally:
        stop.set()
        hog.join()
    for churn in range(
        6
    ):  # other tools, each heavy, in turn: evictions free memory the allocator hands back
        ArgumentCheck().check(f"churn{churn}", _outweighing_tool(20), {})
    rust_patterns._cache.clear()  # pyright: ignore[reportPrivateUsage]
    gateway_arguments._shared.clear()  # pyright: ignore[reportPrivateUsage]
    verdicts.append(ArgumentCheck().check("tool", _outweighing_tool(), {}))
    assert verdicts[0] == verdicts[1] == verdicts[2]
    assert len(verdicts[0]) == 1 and "too many large patterns" in verdicts[0][0].problem
    assert (
        busy_verdict == ()
    )  # 200 ordinary patterns are not "large", busy process or not
    assert weights == [
        rust_patterns.weight_mib(f"^k{i}$|.{{{10000 + i}}}") for i in range(150)
    ]


def test_a_new_run_reuses_what_an_earlier_one_decided_about_a_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``ArgumentCheck`` is made for every run: the checker for a schema is kept for the process, by a hash of the
    schema, so the second run neither walks the references nor builds a validator again."""
    reads: list[int] = []
    real = ArgumentCheck._compile  # pyright: ignore[reportPrivateUsage]

    def counted(schema: Mapping[str, Any]) -> object:
        reads.append(1)
        return real(schema)

    monkeypatch.setattr(ArgumentCheck, "_compile", staticmethod(counted))
    schema = {
        "type": "object",
        "properties": {"a": {"type": "integer"}, "b": {"type": "string"}},
    }
    reordered = {
        "properties": {"b": {"type": "string"}, "a": {"type": "integer"}},
        "type": "object",
    }
    assert ArgumentCheck().check("tool", schema, {"a": 1}) == ()
    assert ArgumentCheck().check("tool", schema, {"a": "x"}) != ()
    assert (
        ArgumentCheck().check("other", reordered, {"a": 1}) == ()
    )  # the same schema, its keys in another order
    assert len(reads) == 1
    changed = {**schema, "required": ["a"]}
    assert ArgumentCheck().check("tool", changed, {}) != ()
    assert len(reads) == 2


def test_a_refusal_a_call_showed_is_kept_for_new_runs_too() -> None:
    broken = {
        "type": "object",
        "properties": {"x": {"$ref": "#/$defs/y"}},
        "$defs": {"y": {"$ref": "#/$defs/missing"}},
    }
    first = ArgumentCheck().check("tool", broken, {})
    assert len(first) == 1
    assert ArgumentCheck().check("tool", broken, {"x": 1}) == first


def test_a_thousand_anchors_crawl_the_registry_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every anchor lookup used to crawl the whole schema again: 1000 anchors took seconds before the first call."""
    from referencing import Registry

    crawls: list[int] = []
    real = Registry.crawl

    def counted(self: Registry[Any]) -> Registry[Any]:
        crawls.append(1)
        return real(self)

    monkeypatch.setattr(Registry, "crawl", counted)
    anchors = 1000
    schema = {
        "type": "object",
        "$defs": {
            f"d{i}": {"$anchor": f"A{i}", "type": "integer"} for i in range(anchors)
        },
        "properties": {f"p{i}": {"$ref": f"#A{i}"} for i in range(anchors)},
    }
    check = ArgumentCheck()
    assert check.check("tool", schema, {}) == ()
    assert check.check("tool", schema, {"p999": "s"}) != ()
    assert len(crawls) < 20, f"{len(crawls)} crawls for {anchors} anchors"


def _reversed_properties(schema: dict[str, Any]) -> dict[str, Any]:
    return {**schema, "properties": dict(reversed(list(schema["properties"].items())))}


def test_a_broken_reference_under_a_second_dynamic_anchor_is_refused_whatever_the_key_order() -> (
    None
):
    """The anchor ``node`` is defined twice and the second one reads a reference that does not resolve from where a
    ``$dynamicRef`` can put it. Every call reaching it would raise, so the tool is refused up front, in either
    order of the keys, with the reason."""
    for schema in (_DYNAMIC, _reversed_properties(_DYNAMIC)):
        (refusal,) = ArgumentCheck().check("tool", schema, {})
        assert "unresolvable reference #/$defs/only" in refusal.problem


def test_overriding_a_dynamic_anchor_is_not_a_reason_to_refuse_the_tool() -> None:
    """That is what ``$dynamicRef`` is for: the same schema with nothing broken under the second anchor is accepted,
    in either order of the keys, and answers as stock jsonschema does."""
    from jsonschema import Draft202012Validator

    plain = copy.deepcopy(_DYNAMIC)
    plain["$defs"]["C"]["$defs"]["n"]["properties"] = {}
    calls: list[dict[str, Any]] = [
        {},
        {"a": {"kid": {}}},
        {"c": {"kid": {"z": 1}}},
        {"a": {"kid": 1}},
    ]
    for schema in (plain, _reversed_properties(plain)):
        check = ArgumentCheck()
        for call in calls:
            ours = check.check("tool", schema, call)
            assert not ours or not isinstance(ours[0], SchemaRefusal), call
            assert (ours == ()) == Draft202012Validator(schema).is_valid(call), call


def test_a_dynamic_anchor_defined_once_is_an_ordinary_reference() -> None:
    schema = {
        "$id": "http://x/tree",
        "type": "object",
        "$dynamicAnchor": "node",
        "properties": {"kid": {"$dynamicRef": "#node"}, "n": {"type": "integer"}},
    }
    check = ArgumentCheck()
    assert check.readable("tool", schema) is True
    assert check.check("tool", schema, {"kid": {"n": 1}}) == ()
    assert check.check("tool", schema, {"kid": {"n": "s"}}) != ()


@pytest.mark.parametrize(
    "schema",
    [
        {
            "$defs": {"a": {"$dynamicRef": "#/$defs/a"}},
            "properties": {"x": {"$ref": "#/$defs/a"}},
        },
        {
            "$defs": {"a": {"$ref": "#/$defs/b"}, "b": {"$dynamicRef": "#/$defs/a"}},
            "properties": {"x": {"$ref": "#/$defs/a"}},
        },
        {
            "$schema": "https://json-schema.org/draft/2019-09/schema",
            "$recursiveRef": "#",
        },
    ],
)
def test_a_loop_through_a_dynamic_or_recursive_reference_is_refused_up_front_for_every_call(
    schema: dict[str, Any],
) -> None:
    check = ArgumentCheck()
    verdicts = {check.check("tool", schema, call) for call in ({}, {"x": 1}, {"y": 1})}
    (only,) = verdicts
    assert len(only) == 1 and "leads back to itself" in only[0].problem


@pytest.mark.parametrize(
    "keyword_schema",
    [
        {"extends": {"properties": {"x": {"$ref": "#/definitions/nope"}}}},
        {
            "extends": [
                {"type": "object"},
                {"properties": {"x": {"$ref": "#/definitions/nope"}}},
            ]
        },
        {"disallow": [{"properties": {"x": {"$ref": "#/definitions/nope"}}}]},
        {"type": ["string", {"properties": {"x": {"$ref": "#/definitions/nope"}}}]},
    ],
)
def test_draft_3_extends_disallow_and_type_schemas_are_walked(
    keyword_schema: dict[str, Any],
) -> None:
    schema = {"$schema": "http://json-schema.org/draft-03/schema#", **keyword_schema}
    check = ArgumentCheck()
    verdicts = {check.check("tool", schema, call) for call in ({}, {"x": 1})}
    (only,) = verdicts
    assert (
        len(only) == 1
        and "unresolvable reference #/definitions/nope" in only[0].problem
    )


def _at_stack_depth(
    depth: int, call: Callable[[], tuple[FieldError, ...]]
) -> tuple[FieldError, ...]:
    if depth == 0:
        return call()
    return _at_stack_depth(depth - 1, call)


def _nested(levels: int) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object"}
    cursor = schema
    for _ in range(levels):
        cursor["properties"] = {"p": {"type": "object"}}
        cursor = cursor["properties"]["p"]
    return schema


@pytest.mark.parametrize("stack", [0, 300])
def test_the_depth_limit_is_counted_not_left_to_the_stack(stack: int) -> None:
    refused = _at_stack_depth(
        stack, lambda: ArgumentCheck().check("tool", _nested(120), {})
    )
    accepted = _at_stack_depth(
        stack, lambda: ArgumentCheck().check("tool", _nested(15), {})
    )
    assert len(refused) == 1 and "nested too deeply" in refused[0].problem
    assert accepted == ()


def test_a_schema_unreadable_is_logged_once_per_process_not_once_per_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    broken = {"type": "object", "properties": {"r": {"$ref": "#/$defs/missing"}}}
    with caplog.at_level(logging.WARNING):
        for _ in range(3):  # three runs, each with an ArgumentCheck of its own
            ArgumentCheck().check("tool", broken, {})
    assert (
        sum(r.getMessage() == "gateway.schema_unreadable" for r in caplog.records) == 1
    )


def test_the_once_only_set_is_bounded() -> None:
    from harness_core.gateway import arguments

    for i in range(arguments._MAX_REPORTED + 200):  # pyright: ignore[reportPrivateUsage]
        arguments._report_once("gateway.schema_unreadable", f"tool{i}", "reason")  # pyright: ignore[reportPrivateUsage]
    assert len(arguments._reported) <= arguments._MAX_REPORTED  # pyright: ignore[reportPrivateUsage]


def test_a_schema_that_loops_on_a_path_with_shallow_arguments_is_refused_for_every_call() -> (
    None
):
    """A long used chain of references runs out of stack on the call that uses it: with shallow arguments that is the
    schema's doing, so the tool is refused, not just that call."""
    length = 2000
    defs: dict[str, Any] = {
        f"d{i}": {"$ref": f"#/$defs/d{i + 1}"} for i in range(length)
    }
    defs[f"d{length}"] = {"type": "integer"}
    schema = {
        "type": "object",
        "properties": {"p0": {"$ref": "#/$defs/d0"}},
        "$defs": defs,
    }
    check = ArgumentCheck()
    reaching = check.check("tool", schema, {"p0": 1})
    assert len(reaching) == 1 and "loops or nests too deeply" in reaching[0].problem
    assert check.check("tool", schema, {}) == reaching
