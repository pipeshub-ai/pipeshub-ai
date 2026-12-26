"""C4: every schema ``pattern`` means the same thing to the Tool Gateway, pydantic (Rust regex) and zod (JS RegExp).

``\\s`` / ``\\S`` are not one set: Python ``re`` (the gateway's old engine) counts U+001C-U+001F and U+0085, Rust ``regex`` counts U+0085
(Unicode White_Space, not U+001C-U+001F), and JavaScript counts U+FEFF (ECMA-262 WhiteSpace, not U+0085 or
U+001C-U+001F). A pattern written with them accepted a path in one validator that another refused, and the
generative test (``test_c4_generative``) saw it only when hypothesis happened to draw such a character.

The gateway matches with Python's ``re`` (stock jsonschema), so the contracts' own patterns are what keeps the three engines in step: they are spelled portably, and this test holds them to it. Both halves here are deterministic and do not depend on any draw:

* ``test_c4_every_pattern_reads_the_same_in_the_gateway_pydantic_and_zod`` takes every ``pattern`` / ``patternProperties``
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

# Instances, not schema: a field called ``pattern`` in an example or a default is data.
SCHEMA_DATA_KEYWORDS = frozenset({"examples", "default", "const", "enum"})
# Keywords whose value maps a name the author chose to a subschema: ``pattern`` there is a field.
SCHEMA_NAME_MAPS = frozenset({"properties", "$defs", "definitions", "dependentSchemas", "dependencies"})

# The union of every engine's whitespace: Python str.isspace, Rust White_Space, ECMAScript WhiteSpace + LineTerminator.
# Spelled with \x / \u escapes, which all three engines read the same inside a character class. Every constant here
# is an escape, never the invisible character itself, so a reviewer can read it.
#
# Pytest imports this module, so Hypothesis adds these characters' string literals to the pool its draws mix in
# (``providers._get_local_constants`` reads every loaded project module). That is deliberate: the generative test
# in test_c4_generative.py now meets U+FEFF, U+0085 and U+001C-U+001F on every run, not only when another module
# happens to carry one (G-148).
WHITESPACE_CLASS = (
    r"\t-\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)
# The code points the engines split on (and one in each neighbouring group).
SPLITTERS = ("\ufeff", "\x85", "\x1c", "\x1d", "\x1e", "\x1f")
WHITESPACE_PROBES = (*SPLITTERS, " ", "\t", "\n", "\xa0", "\u2028", "\u3000")

_PROBE_CODE_POINTS = [
    *range(0x00, 0x21),
    *range(0x7F, 0xA1),
    0x1680, 0x180E, *range(0x2000, 0x2010), *range(0x2028, 0x2030), 0x205F, 0x2060, 0x3000, 0xFEFF, 0xFFFE, 0xFFFF,
    0xE000, 0x10000, 0x1F600,
    *map(ord, "aZ09_-./@:?#\\\xe9\u0130\u212a\u017f"),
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


def _pattern_keywords(
    node: object, where: str = "#", *, names: bool = False
) -> Iterator[tuple[str, str]]:
    """Every ``pattern`` and ``patternProperties`` key in a schema, leaving out values that are data, not schema.

    It reads the schema by its keywords, not its data:
    ``examples``, ``default``, ``const`` and ``enum`` hold instances, and an instance may have a field called
    ``pattern`` (``pending-approvals`` does). In a name-to-schema map such as ``properties`` the keys are names
    the author chose, so those words are fields there.
    """
    if isinstance(node, dict):
        for key, value in node.items():
            if names:
                yield from _pattern_keywords(value, f"{where}/{key}")
                continue
            if key in SCHEMA_DATA_KEYWORDS:
                continue
            if key == "pattern" and isinstance(value, str):
                yield value, where
            elif key == "patternProperties" and isinstance(value, dict):
                for pattern in value:
                    yield pattern, f"{where}/patternProperties"
            yield from _pattern_keywords(
                value,
                f"{where}/{key}",
                names=key in SCHEMA_NAME_MAPS and isinstance(value, dict),
            )
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _pattern_keywords(value, f"{where}/{i}")


def _patterns() -> dict[str, str]:
    """Every distinct pattern in every contract schema, with one place it is written."""
    found: dict[str, str] = {}
    docs = {p: load_schema(p) for p in all_schema_files()}
    for path in sorted(CONTRACTS_ROOT.rglob("*.schema.json")):
        docs.setdefault(path, json.loads(path.read_text(encoding="utf-8")))
    for path, doc in docs.items():
        for pattern, where in _pattern_keywords(doc):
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


def _positions(length: int, most: int = 40) -> list[int]:
    """Every position of a short string; for a long one the ends and evenly spaced points, never a cut-off."""
    if length + 1 <= most:
        return list(range(length + 1))
    edge = most // 4
    spaced = range(0, length + 1, max(1, (length + 1) // edge))
    return sorted({*range(edge), *range(length + 1 - edge, length + 1), *spaced})


def _variants(base: str, probes: tuple[str, ...]) -> list[str]:
    """``base`` itself, and with each probe inserted at, and substituted for the character at, sampled positions.

    The whole seed is kept: a pattern that needs 67 characters (``pending-approvals``) must still have a string
    its engines accept, or the test would pass without ever checking an accepted value.
    """
    out = {base, *probes}
    for i in _positions(len(base)):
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


# Finding each pattern's simplest matches is most of the work: in parts, the test workers share it, and each part has
# the whole time limit. Every pattern is in exactly one part.
_PARTS = 8


@pytest.mark.timeout(300)
@pytest.mark.parametrize("part", range(_PARTS))
def test_c4_every_pattern_reads_the_same_in_gateway_pydantic_and_zod(part: int) -> None:
    _require_node()
    every = _patterns()
    assert len(every) > 60, "the walk found almost no patterns: it is broken"
    patterns = {p: every[p] for p in sorted(every)[part::_PARTS]}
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
    accepted: set[str] = set()
    for (pattern, strings), js_verdicts in zip(jobs, js, strict=True):
        # What the Tool Gateway runs: Python's `re`, through jsonschema.
        rust = SchemaValidator(core_schema.str_schema(pattern=pattern))
        for text, in_js in zip(strings, js_verdicts, strict=True):
            in_gateway = re.search(pattern, text) is not None
            if text.endswith("\n") and "$" in pattern:
                # The one documented gap (`arguments.py`): Python's `$` also matches before a final newline, which
                # pydantic and zod refuse. Not read as a disagreement here; the other two engines must still agree.
                in_gateway = None
            try:
                rust.validate_python(text)
                in_pydantic = True
            except ValidationError:
                in_pydantic = False
            if in_gateway is not False and in_pydantic and in_js:
                accepted.add(pattern)
            if in_gateway not in (None, in_pydantic) or in_pydantic != in_js:
                disagreements.append(
                    (
                        patterns[pattern],
                        pattern,
                        text,
                        {"gateway": in_gateway, "pydantic": in_pydantic, "zod": in_js},
                    )
                )
    # One line per pattern and probe code point keeps a failure readable.
    seen: set[tuple[str, str]] = set()
    unique = [
        d
        for d in disagreements
        if (d[1], d[2][:1]) not in seen and not seen.add((d[1], d[2][:1]))
    ]
    assert [patterns[p] for p in patterns if p not in accepted] == [], (
        "no probe string was accepted by all three engines: the test never saw a valid value for these"
    )
    assert unique[:10] == [], (
        f"{len(disagreements)} strings get different verdicts in the gateway, pydantic and zod"
    )


def test_c4_no_pattern_leans_on_an_engine_defined_class() -> None:
    """``\\s \\S \\w \\W \\d \\D \\b \\B \\p`` and an unescaped ``.`` are the classes the engines define differently."""
    leaning = {where: p for p, where in _patterns().items() if _engine_defined(p)}
    assert leaning == {}, (
        "spell the set out as an explicit class (see WHITESPACE_CLASS)"
    )


_WHITESPACE_MARKERS = (r"\x1c", r"\x85", r"\ufeff", r"\u2028", r"\u3000", r"\xa0")


def test_c4_every_whitespace_class_in_a_schema_is_the_whole_class() -> None:
    """A class that drops one of the thirty code points would leave an engine accepting it again."""
    users, partial = [], []
    for pattern, where in _patterns().items():
        for found in _BRACKET_CLASS.finditer(pattern):
            body = found.group(0)[1:-1]
            if not any(marker in body for marker in _WHITESPACE_MARKERS):
                continue
            users.append(where)
            if not (body.startswith("^") and body.endswith(WHITESPACE_CLASS)):
                partial.append((where, found.group(0)))
    assert len(users) >= 8, "the walk found almost no whitespace classes: it is broken"
    assert partial == []


_COUNTED = re.compile(r"\{\d+(?:,\d*)?\}")
_ESCAPE_ABOVE_ASCII = re.compile(r"\\u[0-9a-fA-F]{4}|\\x[89a-fA-F][0-9a-fA-F]")


def _reaches_beyond_ascii(fragment: str) -> bool:
    """A negated class, a non-ASCII character, or an escape that names one: it can take an astral character."""
    return (
        "[^" in fragment
        or not fragment.isascii()
        or _ESCAPE_ABOVE_ASCII.search(fragment) is not None
    )


def _counted_operands(pattern: str) -> Iterator[str]:
    """The ``[...]`` class or ``(...)`` group each ``{n,m}`` repeats."""
    for found in _COUNTED.finditer(pattern):
        end = found.start()
        if end and pattern[end - 1] == "]":
            start = end - 1
            while start > 0 and not (
                pattern[start] == "[" and pattern[start - 1 : start] != "\\"
            ):
                start -= 1
            yield pattern[start:end]
        elif end and pattern[end - 1] == ")":
            depth, start = 0, end - 1
            while start >= 0:
                if pattern[start] == ")" and pattern[start - 1 : start] != "\\":
                    depth += 1
                elif pattern[start] == "(" and pattern[start - 1 : start] != "\\":
                    depth -= 1
                    if depth == 0:
                        break
                start -= 1
            yield pattern[max(start, 0) : end]


def test_c4_no_counted_repeat_sits_on_a_class_that_reaches_beyond_the_bmp() -> None:
    """zod's RegExp has no ``u`` flag, so ``{n,m}`` counts UTF-16 units there and code points in Python and pydantic.

    A repeated negated class, a class with a non-ASCII character or a non-ASCII escape, or a counted group around
    one, takes an astral character as one unit in two engines and two in the third. Bound the length with
    ``maxLength`` instead, which every engine counts in code points.
    """
    bad = {
        where: pattern
        for pattern, where in _patterns().items()
        if any(_reaches_beyond_ascii(part) for part in _counted_operands(pattern))
    }
    assert bad == {}


@pytest.mark.parametrize(
    "pattern",
    [
        "^[^x]{1,5}$",
        "^(?:[^x]){1,5}$",
        "^(?:a|[^x]){2}$",
        r"^[\u0100-\uffff]{1,5}$",
        r"^[\x80-\xff]{1,5}$",
    ],
)
def test_c4_the_counted_repeat_check_sees_what_it_is_for(pattern: str) -> None:
    assert any(_reaches_beyond_ascii(part) for part in _counted_operands(pattern))


@pytest.mark.parametrize(
    "pattern", ["^[a-z]{1,5}$", "^(?:[A-Za-z0-9]){2}$", "^[0-9a-f]{64}$"]
)
def test_c4_the_counted_repeat_check_leaves_ascii_alone(pattern: str) -> None:
    assert not any(_reaches_beyond_ascii(part) for part in _counted_operands(pattern))


def test_c4_pattern_walk_leaves_out_data_and_keeps_fields_named_pattern() -> None:
    schema = {
        "examples": [{"pattern": "a["}],
        "default": {"pattern": "b["},
        "properties": {
            "pattern": {"type": "string", "pattern": "^c$"},
            "enum": {"type": "string", "pattern": "^d$"},
        },
    }
    assert [p for p, _ in _pattern_keywords(schema)] == ["^c$", "^d$"]


# (schema, example index, path to the string, template with {} for the probe, label, how the string is wrapped)
Wrap = Any
_FIELDS: list[tuple[str, int, tuple[str | int, ...], str, str, Wrap]] = [
    (
        "harness/ext/pipeshub/run-spec.schema.json",
        3,
        ("workspace", "workspaceId"),
        "ws:a{}b:fork:c",
        "fork id",
        None,
    ),
    (
        "harness/ext/pipeshub/run-spec.schema.json",
        3,
        ("workspace", "forkOf", "workspaceId"),
        "ws:a{}b",
        "parent id",
        None,
    ),
    (
        "harness/ext/pipeshub/run-spec.schema.json",
        3,
        ("environment",),
        "/cache/a{}b",
        "cache path",
        lambda t: {"environmentId": "env-1", "level": "agent", "cachePaths": [t]},
    ),
    (
        "harness/ext/pipeshub/run-spec.schema.json",
        3,
        ("repository",),
        "https://h/a{}b",
        "repository url",
        lambda t: {"url": t},
    ),
    (
        "harness/core/policy/release.schema.json",
        0,
        ("engineIsolation", "installGuide"),
        "https://h/a{}b",
        "install guide",
        None,
    ),
    (
        "harness/ext/pipeshub/api/schedule-create-arguments.schema.json",
        0,
        ("name",),
        "{}",
        "blank name",
        None,
    ),
    (
        "harness/ext/pipeshub/api/schedule-create-arguments.schema.json",
        0,
        ("ask",),
        "{}",
        "blank ask",
        None,
    ),
    (
        "harness/ext/pipeshub/api/schedule-find-arguments.schema.json",
        1,
        ("query",),
        "{}",
        "blank query",
        None,
    ),
    (
        "harness/ext/pipeshub/api/schedule-update-arguments.schema.json",
        0,
        ("ask",),
        "{}",
        "blank update ask",
        None,
    ),
    (
        "harness/ext/pipeshub/api/schedule-update-arguments.schema.json",
        0,
        ("name",),
        "{}",
        "blank update name",
        None,
    ),
]


def _place(rel: str, index: int, path: tuple[str | int, ...], value: object) -> object:
    schema = next(s for s in instance_schemas() if s.rel == rel)
    instance = copy.deepcopy(schema.examples[index])
    target: Any = instance
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value
    return instance


def _instance(
    rel: str,
    index: int,
    path: tuple[str | int, ...],
    template: str,
    probe: str,
    wrap: Wrap,
) -> object:
    text = template.format(probe)
    return _place(rel, index, path, text if wrap is None else wrap(text))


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
    ("rel", "index", "path", "template", "label", "wrap"),
    _FIELDS,
    ids=[f[4] for f in _FIELDS],
)
def test_c4_whitespace_in_a_pattern_is_refused_by_every_validator(
    rel: str,
    index: int,
    path: tuple[str | int, ...],
    template: str,
    label: str,
    wrap: Wrap,
) -> None:
    _require_node()
    control = [_instance(rel, index, path, template, "x", wrap)]
    assert _verdicts(rel, control) == [(True, True, True)], (
        f"{label}: the clean value must pass everywhere"
    )

    # `\S` alone: refuse a value that is only whitespace, accept one with a real character.
    blank = template == "{}"
    probes = WHITESPACE_PROBES
    values = [p * 3 if blank else p for p in probes]
    instances = [_instance(rel, index, path, template, v, wrap) for v in values]
    verdicts = _verdicts(rel, instances)
    assert {
        label: [
            (repr(p), v)
            for p, v in zip(probes, verdicts, strict=True)
            if v != (False, False, False)
        ]
    } == {label: []}
    if blank:
        mixed = [_instance(rel, index, path, template, f"a{p}", wrap) for p in probes]
        assert set(_verdicts(rel, mixed)) == {(True, True, True)}


@pytest.mark.timeout(180)
def test_c4_install_guide_length_is_counted_in_code_points_by_every_engine() -> None:
    """251 emoji used to be one unit each in Python and pydantic and two in zod, against ``{1,500}``."""
    _require_node()
    rel = "harness/core/policy/release.schema.json"
    path = ("engineIsolation", "installGuide")
    emoji = "\U0001f600"
    prefix = "https://"  # 8 code points; the guide may hold 508, so 500 after it
    counts = (1, 250, 251, 500, 501)
    instances = [_place(rel, 0, path, prefix + emoji * n) for n in counts]
    assert dict(zip(counts, _verdicts(rel, instances), strict=True)) == {
        1: (True, True, True),
        250: (True, True, True),
        251: (True, True, True),
        500: (True, True, True),
        501: (False, False, False),
    }
