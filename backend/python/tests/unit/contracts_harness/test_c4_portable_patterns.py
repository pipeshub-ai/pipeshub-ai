"""C4: every schema ``pattern`` means the same thing to Python ``re``, pydantic (Rust regex) and zod (JS RegExp).

``\\s`` / ``\\S`` are not one set: Python ``re`` counts U+001C-U+001F and U+0085, Rust ``regex`` counts U+0085
(Unicode White_Space, not U+001C-U+001F), and JavaScript counts U+FEFF (ECMA-262 WhiteSpace, not U+0085 or
U+001C-U+001F). A pattern written with them accepted a path in one validator that another refused, and the
generative test (``test_c4_generative``) saw it only when hypothesis happened to draw such a character.

Both halves here are deterministic and do not depend on any draw:

* ``test_c4_every_pattern_reads_the_same_in_python_pydantic_and_zod`` takes every ``pattern`` / ``patternProperties``
  key in every contract schema, builds strings from it (the simplest few matches, with a probe character inserted
  at, or substituted for, each position) and demands one verdict from all three engines.
* ``test_c4_whitespace_in_a_pattern_is_refused_by_every_validator`` drives the fields that were affected through
  the generated pydantic models and zod models, with the code points that split the engines.

Write "not whitespace" as ``[^<WHITESPACE>]``, never ``\\S``; ``\\w``, ``\\d`` and ``\\b`` are not allowed either.
"""

from __future__ import annotations

import copy
import json
import re
import subprocess
from typing import TYPE_CHECKING, Any

import pytest
from hypothesis import HealthCheck, find, settings
from hypothesis import strategies as st
from pydantic import ValidationError
from pydantic_core import SchemaValidator, core_schema

from harness_core.contracts import validate_contract

from .support import (
    CONTRACTS_ROOT,
    NODE_APP,
    all_schema_files,
    instance_schemas,
    load_schema,
    node_available,
    run_node,
    validator,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

# The union of every engine's whitespace: Python str.isspace, Rust White_Space, ECMAScript WhiteSpace + LineTerminator.
# Spelled with \x / \u escapes, which all three engines read the same inside a character class.
WHITESPACE_CLASS = r"\t-\r\x1c-\x20\x85\xa0  -     　﻿"
# The code points the engines split on (and one in each neighbouring group).
SPLITTERS = ("﻿", "\x85", "\x1c", "\x1d", "\x1e", "\x1f")
WHITESPACE_PROBES = (*SPLITTERS, " ", "\t", "\n", "\xa0", " ", "　")

_PROBE_CODE_POINTS = [
    *range(0x00, 0x21),
    *range(0x7F, 0xA1),
    0x1680, 0x180E, *range(0x2000, 0x2010), *range(0x2028, 0x2030), 0x205F, 0x2060, 0x3000, 0xFEFF, 0xFFFE, 0xFFFF,
    0xE000, 0x10000, 0x1F600,
    *map(ord, "aZ09_-./@:?#\\éİKſ"),
]  # fmt: skip
PROBES = tuple(dict.fromkeys(chr(c) for c in _PROBE_CODE_POINTS))
# A pattern that still reads a class the engines disagree on gets every BMP code point, not only PROBES.
_CLASS_ESCAPE = re.compile(r"(?<!\\)(?:\\\\)*\\[sSwWdDbBpP]")
_BRACKET_CLASS = re.compile(r"\[\^?(?:\\.|[^\]\\])*\]")
_BARE_DOT = re.compile(r"(?<!\\)(?:\\\\)*\.")


def _engine_defined(pattern: str) -> bool:
    """A class escape anywhere, or a ``.`` outside a ``[...]`` class (where it is a literal dot)."""
    return bool(
        _CLASS_ESCAPE.search(pattern)
        or _BARE_DOT.search(_BRACKET_CLASS.sub("[]", pattern))
    )


_BMP = tuple(chr(c) for c in range(0x10000) if not 0xD800 <= c < 0xE000)


def _patterns() -> dict[str, str]:
    """Every distinct pattern in every contract schema, with one place it is written."""
    found: dict[str, str] = {}

    def walk(node: object, where: str) -> Iterator[tuple[str, str]]:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "pattern" and isinstance(value, str):
                    yield value, where
                elif key == "patternProperties" and isinstance(value, dict):
                    for pattern in value:
                        yield pattern, f"{where}/patternProperties"
                yield from walk(value, f"{where}/{key}")
        elif isinstance(node, list):
            for i, value in enumerate(node):
                yield from walk(value, f"{where}/{i}")

    docs = {p: load_schema(p) for p in all_schema_files()}
    for path in sorted(CONTRACTS_ROOT.rglob("*.schema.json")):
        docs.setdefault(path, json.loads(path.read_text(encoding="utf-8")))
    for path, doc in docs.items():
        for pattern, where in walk(doc, "#"):
            found.setdefault(
                pattern, f"{path.relative_to(CONTRACTS_ROOT).as_posix()}{where[1:]}"
            )
    return found


def _bases(pattern: str) -> list[str]:
    """The simplest few strings the pattern accepts (deterministic: ``find`` shrinks, it does not draw)."""
    anchored = pattern.startswith("^") and pattern.endswith("$")
    strategy = st.from_regex(
        re.compile(pattern[:-1] + r"\Z" if pattern.endswith("$") else pattern),
        fullmatch=anchored,
    )
    out = []
    for minimum in (0, 3, 8):
        try:
            found = find(
                strategy,
                lambda s, n=minimum: len(s) >= n,
                settings=settings(
                    database=None,
                    derandomize=True,
                    max_examples=2000,
                    suppress_health_check=list(HealthCheck),
                ),
            )
        except Exception:  # no match of that length; the shorter ones still probe
            continue
        out.append(found)
    return list(dict.fromkeys(out))


def _variants(base: str, probes: tuple[str, ...]) -> list[str]:
    """``base`` with each probe inserted at, and substituted for the character at, every position."""
    base = base[:24]
    out = {*probes}
    for i in range(len(base) + 1):
        for probe in probes:
            out.add(base[:i] + probe + base[i:])
            if i < len(base):
                out.add(base[:i] + probe + base[i + 1 :])
    return sorted(out)


def _node_verdicts(jobs: list[tuple[str, list[str]]]) -> list[list[bool]]:
    script = (
        "const jobs = JSON.parse(require('fs').readFileSync(0, 'utf8'));"
        "console.log(JSON.stringify(jobs.map(({p, s}) => { const r = new RegExp(p); return s.map((x) => r.test(x)); })));"
    )
    proc = subprocess.run(
        ["node", "-e", script],
        input=json.dumps([{"p": p, "s": s} for p, s in jobs]),
        capture_output=True,
        text=True,
        cwd=NODE_APP,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    verdicts: list[list[bool]] = json.loads(proc.stdout)
    return verdicts


def _require_node() -> None:
    reason = node_available()
    if reason is not None:
        pytest.skip(reason)


@pytest.mark.timeout(300)
def test_c4_every_pattern_reads_the_same_in_python_pydantic_and_zod() -> None:
    _require_node()
    patterns = _patterns()
    assert len(patterns) > 60, "the walk found almost no patterns: it is broken"
    jobs: list[tuple[str, list[str]]] = []
    for pattern in patterns:
        probes = _BMP if _engine_defined(pattern) else PROBES
        strings = {
            s for base in _bases(pattern) or [""] for s in _variants(base, PROBES)
        }
        if probes is _BMP:
            strings |= {f"/{c}" for c in _BMP} | {f"a{c}a" for c in _BMP}
        jobs.append((pattern, sorted(strings)))
    js = _node_verdicts(jobs)

    disagreements = []
    for (pattern, strings), js_verdicts in zip(jobs, js, strict=True):
        # Python's `$` also matches before a trailing newline, the other two do not: compare the strict reading.
        python_re = re.compile(
            pattern[:-1] + r"\Z" if pattern.endswith("$") else pattern
        )
        rust = SchemaValidator(core_schema.str_schema(pattern=pattern))
        for text, in_js in zip(strings, js_verdicts, strict=True):
            in_python = python_re.search(text) is not None
            try:
                rust.validate_python(text)
                in_pydantic = True
            except ValidationError:
                in_pydantic = False
            if not in_python == in_pydantic == in_js:
                disagreements.append(
                    (
                        patterns[pattern],
                        pattern,
                        text,
                        {"python": in_python, "pydantic": in_pydantic, "zod": in_js},
                    )
                )
    # One line per pattern and probe code point keeps a failure readable.
    seen: set[tuple[str, str]] = set()
    unique = [
        d
        for d in disagreements
        if (d[1], d[2][:1]) not in seen and not seen.add((d[1], d[2][:1]))
    ]
    assert unique[:10] == [], (
        f"{len(disagreements)} strings get different verdicts in Python re, pydantic and zod"
    )


def test_c4_no_pattern_leans_on_an_engine_defined_class() -> None:
    """``\\s \\S \\w \\W \\d \\D \\b \\B \\p`` and an unescaped ``.`` are the classes the engines define differently."""
    leaning = {where: p for p, where in _patterns().items() if _engine_defined(p)}
    assert leaning == {}, (
        "spell the set out as an explicit class (see WHITESPACE_CLASS)"
    )


# (schema, example index, path to the string, template with {} for the probe, what the template means)
_FIELDS: list[tuple[str, int, tuple[str | int, ...], str, str]] = [
    (
        "harness/ext/pipeshub/run-spec.schema.json",
        3,
        ("workspace", "workspaceId"),
        "ws:a{}b:fork:c",
        "fork id",
    ),
    (
        "harness/ext/pipeshub/run-spec.schema.json",
        3,
        ("workspace", "forkOf", "workspaceId"),
        "ws:a{}b",
        "parent id",
    ),
    (
        "harness/ext/pipeshub/run-spec.schema.json",
        3,
        ("environment",),
        "/cache/a{}b",
        "cache path",
    ),
    (
        "harness/ext/pipeshub/api/schedule-create-arguments.schema.json",
        0,
        ("name",),
        "{}",
        "blank name",
    ),
    (
        "harness/ext/pipeshub/api/schedule-find-arguments.schema.json",
        1,
        ("query",),
        "{}",
        "blank query",
    ),
]


def _instance(
    rel: str, index: int, path: tuple[str | int, ...], template: str, probe: str
) -> object:
    schema = next(s for s in instance_schemas() if s.rel == rel)
    instance = copy.deepcopy(schema.examples[index])
    target: Any = instance
    for part in path[:-1]:
        target = target[part]
    text = template.format(probe)
    if path == ("environment",):
        target["environment"] = {
            "environmentId": "env-1",
            "level": "agent",
            "cachePaths": [text],
        }
    else:
        target[path[-1]] = text
    return instance


def _verdicts(rel: str, instances: list[object]) -> list[tuple[bool, bool, bool]]:
    schema = next(s for s in instance_schemas() if s.rel == rel)
    zod = run_node(
        "parse",
        [{"schema": rel, "json": json.dumps(i, ensure_ascii=False)} for i in instances],
    )
    out = []
    for instance, z in zip(instances, zod, strict=True):
        try:
            validate_contract(schema.model(), instance)
            pydantic_ok = True
        except ValidationError:
            pydantic_ok = False
        out.append((validator(schema).is_valid(instance), pydantic_ok, bool(z["ok"])))
    return out


@pytest.mark.timeout(180)
@pytest.mark.parametrize(
    ("rel", "index", "path", "template", "label"), _FIELDS, ids=[f[4] for f in _FIELDS]
)
def test_c4_whitespace_in_a_pattern_is_refused_by_every_validator(
    rel: str, index: int, path: tuple[str | int, ...], template: str, label: str
) -> None:
    _require_node()
    control = [_instance(rel, index, path, template, "x")]
    assert _verdicts(rel, control) == [(True, True, True)], (
        f"{label}: the clean value must pass everywhere"
    )

    blank = (
        template == "{}"
    )  # `\S` alone: refuse a value that is only whitespace, accept one with a real character
    probes = WHITESPACE_PROBES
    values = [p * 3 if blank else p for p in probes]
    instances = [_instance(rel, index, path, template, v) for v in values]
    verdicts = _verdicts(rel, instances)
    assert {
        label: [
            (repr(p), v)
            for p, v in zip(probes, verdicts, strict=True)
            if v != (False, False, False)
        ]
    } == {label: []}
    if blank:
        mixed = [_instance(rel, index, path, template, f"a{p}") for p in probes]
        assert set(_verdicts(rel, mixed)) == {(True, True, True)}
