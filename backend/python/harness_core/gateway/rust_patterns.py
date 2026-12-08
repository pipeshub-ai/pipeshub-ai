"""A tool schema's ``pattern`` matched with the regex engine pydantic uses (G-148).

A tool's argument schema is read by this gateway with ``jsonschema`` and, behind it, by pydantic (and zod) models.
Python's ``re`` and the Rust ``regex`` crate behind pydantic-core read some patterns differently (``$`` also
matches before a final newline in Python only; ``\\s`` differs on a few code points), so an argument one accepted
the other refused. The gateway therefore matches ``pattern`` and ``patternProperties`` keys with pydantic-core's
own engine: ``str_schema(pattern=...)`` searches the text, as ``jsonschema`` does, so the verdicts are the models'.

The schema is not rewritten. ``jsonschema`` keeps resolving ``$ref`` and ``$dynamicRef`` as it always did, and a
message shows the author's pattern untouched.

What is not pydantic's reading, on purpose:

* A pattern the Rust engine cannot compile (a lookaround, a backreference, ``\\Z``) is matched with Python's ``re``,
  as this gateway did before, and logged with the tool's name. Python's ``$`` then still matches before a final
  newline for that pattern, which zod refuses; no first-party schema uses such a pattern.
* A pattern neither engine compiles is not enforced (logged); every other keyword still is.
* A schema with a ``$ref`` that does not resolve (remote ones are never fetched) is refused for every call, decided once
  when it is compiled (``arguments.ArgumentCheck``): validation a call could switch off by reaching the broken
  branch would protect nothing.
* Compiled Rust patterns can be large (``\\w{209}`` is about 11 MiB), so they are held with the tool's validator and
  freed with it, and a tool may hold only a bounded estimated weight of them (``_WEIGHT_BUDGET``): the rest use
  Python's ``re``, which stores a counted repeat compactly.
* Draft 2019-09 keeps jsonschema's own ``unevaluatedProperties`` walk (it follows ``$recursiveRef``), whose
  ``patternProperties`` keys are matched by Python's ``re``.
"""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache, lru_cache
from typing import TYPE_CHECKING, Any, cast

import attrs
from jsonschema import _keywords
from jsonschema._utils import extras_msg, is_valid
from jsonschema.exceptions import ValidationError
from jsonschema.validators import extend, validator_for
from pydantic_core import SchemaError, SchemaValidator, core_schema
from pydantic_core import ValidationError as _PydanticValidationError

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping


_log = logging.getLogger(__name__)


# Instances, not schema: a field called ``pattern`` in an example or a default is data.
SCHEMA_DATA_KEYWORDS = frozenset({"examples", "default", "const", "enum"})
# Keywords whose value maps a name the author chose to a subschema: ``pattern`` there is a field.
SCHEMA_NAME_MAPS = frozenset(
    {"properties", "$defs", "definitions", "dependentSchemas", "dependencies"}
)

_AD_HOC_CACHE = 16
_MAX_PATTERN_LENGTH = 2048
_MAX_PATTERNS_PER_TOOL = 64
# An estimate, not a measurement: a Unicode class repeated n times compiles to about n x 50 KiB in the Rust engine,
# up to its own 10 MiB limit. 400 units is about 40 MiB of compiled patterns for one tool.
_WEIGHT_BUDGET = 400
_UNICODE_CLASS = re.compile(r"\\[wWpP]|\[\[:|\(\?i")
_REPEAT = re.compile(r"\{(\d+)(?:,(\d*))?\}")

Program = SchemaValidator | re.Pattern[str] | None


def _rust(pattern: str) -> SchemaValidator | None:
    try:
        return SchemaValidator(core_schema.str_schema(pattern=pattern))
    except SchemaError:
        return None


def _python(pattern: str, tool: str | None) -> re.Pattern[str] | None:
    """The pattern in Python's ``re``, for what the Rust engine cannot compile (a lookaround, a backreference)."""
    fields = {"tool_name": tool or "", "pattern_length": len(pattern)}
    try:
        program = re.compile(pattern)
    except re.error:
        _log.warning("gateway.pattern_uncompilable", extra=fields)
        return None
    _log.warning("gateway.pattern_unsupported", extra=fields)
    return program


def _weight(pattern: str) -> int:
    """The estimated cost of compiling ``pattern`` in the Rust engine, in the units of ``_WEIGHT_BUDGET``."""
    if not _UNICODE_CLASS.search(pattern):
        return 0
    weight = 1
    for low, high in _REPEAT.findall(pattern):
        weight *= max(int(high) if high else int(low), 1)
        weight = min(weight, 10**6)
    return weight


class PatternTable:
    """The compiled patterns of one tool's schema, held with its validator and freed with it."""

    def __init__(self, patterns: Iterable[str], tool: str) -> None:
        self.programs: dict[str, Program] = {}
        spent = 0
        for pattern in dict.fromkeys(patterns):
            weight = _weight(pattern)
            heavy = (
                len(self.programs) >= _MAX_PATTERNS_PER_TOOL
                or len(pattern) > _MAX_PATTERN_LENGTH
                or spent + weight > _WEIGHT_BUDGET
            )
            program = None if heavy else _rust(pattern)
            if program is None:
                self.programs[pattern] = _python(pattern, tool)
            else:
                spent += weight
                self.programs[pattern] = program


@lru_cache(maxsize=_AD_HOC_CACHE)
def _ad_hoc(pattern: str) -> Program:
    return _rust(pattern) or _python(pattern, None)


_active: ContextVar[PatternTable | None] = ContextVar(
    "rust_patterns_active", default=None
)


@contextmanager
def using(table: PatternTable) -> Iterator[None]:
    """Match the patterns of one tool's schema from ``table`` for the duration of a check."""
    token = _active.set(table)
    try:
        yield
    finally:
        _active.reset(token)


def schema_patterns(node: object, *, names: bool = False) -> Iterator[str]:
    """Every ``pattern`` and ``patternProperties`` key in a schema, leaving out values that are data, not schema."""
    if isinstance(node, list):
        for item in cast("list[object]", node):
            yield from schema_patterns(item)
    elif isinstance(node, dict):
        for key, value in cast("dict[str, object]", node).items():
            if names:
                yield from schema_patterns(value)
            elif key in SCHEMA_DATA_KEYWORDS:
                continue
            elif key == "pattern" and isinstance(value, str):
                yield value
            elif key == "patternProperties" and isinstance(value, dict):
                for name, sub in cast("dict[str, object]", value).items():
                    yield name
                    yield from schema_patterns(sub)
            else:
                yield from schema_patterns(
                    value, names=key in SCHEMA_NAME_MAPS and isinstance(value, dict)
                )


def matches(pattern: str, text: str) -> bool:
    """Whether ``pattern`` matches somewhere in ``text``, as pydantic's ``str_schema(pattern=...)`` reads it.

    The pattern is looked up in the table of the tool being checked; one that is not there (a direct call) is
    compiled into a small shared cache.
    """
    table = _active.get()
    program = (
        table.programs[pattern]
        if table and pattern in table.programs
        else _ad_hoc(pattern)
    )
    if program is None:
        return True
    if isinstance(program, re.Pattern):
        return program.search(text) is not None
    try:
        program.validate_python(text)
    except _PydanticValidationError:
        return False
    return True


def _pattern(
    validator: object, pattern: object, instance: object, schema: object
) -> Iterator[ValidationError]:
    v = cast("Any", validator)
    if v.is_type(instance, "string") and not matches(str(pattern), str(instance)):
        yield ValidationError(f"{instance!r} does not match {pattern!r}")


def _pattern_properties(
    validator: object, patterns: object, instance: object, schema: object
) -> Iterator[ValidationError]:
    v = cast("Any", validator)
    if not v.is_type(instance, "object"):
        return
    for pattern, subschema in cast("dict[str, object]", patterns).items():
        for key, value in cast("dict[str, object]", instance).items():
            if matches(pattern, key):
                yield from v.descend(value, subschema, path=key, schema_path=pattern)


def _additional_properties(
    validator: object,
    additional: object,
    instance: object,
    schema: Mapping[str, object],
) -> Iterator[ValidationError]:
    v = cast("Any", validator)
    if not v.is_type(instance, "object"):
        return
    members = cast("dict[str, object]", instance)
    known = cast("dict[str, object]", schema.get("properties", {}))
    patterns = list(cast("dict[str, object]", schema.get("patternProperties", {})))
    extras = [
        key
        for key in members
        if key not in known and not any(matches(p, key) for p in patterns)
    ]
    if v.is_type(additional, "object"):
        for extra in extras:
            yield from v.descend(members[extra], additional, path=extra)
    elif not additional and extras:
        listed = ", ".join(repr(each) for each in sorted(extras, key=str))
        if patterns:
            verb = "does" if len(extras) == 1 else "do"
            expected = ", ".join(repr(each) for each in sorted(patterns))
            yield ValidationError(
                f"{listed} {verb} not match any of the regexes: {expected}"
            )
        else:
            verb = "was" if len(extras) == 1 else "were"
            yield ValidationError(
                f"Additional properties are not allowed ({listed} {verb} unexpected)"
            )


def _evaluated_keys(validator: object, instance: object, schema: object) -> list[str]:
    """The property names ``schema`` evaluates, as ``jsonschema._utils.find_evaluated_property_keys_by_schema``
    finds them, but with ``patternProperties`` keys matched by ``matches``. Keep in step with jsonschema 4.26 (the
    differential test in test_g148 compares the two)."""
    v = cast("Any", validator)
    if v.is_type(schema, "boolean"):
        return []
    node = cast("dict[str, Any]", schema)
    members = cast("dict[str, Any]", instance)
    resolver = cast("Any", validator)
    evolve = cast("Any", validator).evolve
    keys: list[str] = []
    for ref_keyword in ("$ref", "$dynamicRef"):
        ref = node.get(ref_keyword)
        if ref is not None:
            resolved = resolver._resolver.lookup(ref)
            keys.extend(
                _evaluated_keys(
                    evolve(schema=resolved.contents, _resolver=resolved.resolver),
                    instance,
                    resolved.contents,
                )
            )
    properties = node.get("properties")
    if properties is not None and v.is_type(properties, "object"):
        keys += properties.keys() & members.keys()
    for keyword in ("additionalProperties", "unevaluatedProperties"):
        subschema = node.get(keyword)
        if subschema is not None:
            keys += (
                key
                for key, value in members.items()
                if is_valid(v.descend(value, subschema))
            )
    if "patternProperties" in node:
        for key in members:
            for pattern in node["patternProperties"]:
                if matches(pattern, key):
                    keys.append(key)
    for name, subschema in node.get("dependentSchemas", {}).items():
        if name in members:
            keys += _evaluated_keys(validator, instance, subschema)
    for keyword in ("allOf", "oneOf", "anyOf"):
        for subschema in node.get(keyword, []):
            if is_valid(v.descend(instance, subschema)):
                keys += _evaluated_keys(validator, instance, subschema)
    if "if" in node:
        if evolve(schema=node["if"]).is_valid(instance):
            keys += _evaluated_keys(validator, instance, node["if"])
            if "then" in node:
                keys += _evaluated_keys(validator, instance, node["then"])
        elif "else" in node:
            keys += _evaluated_keys(validator, instance, node["else"])
    return keys


def _unevaluated_properties(
    validator: object,
    unevaluated: object,
    instance: object,
    schema: object,
) -> Iterator[ValidationError]:
    v = cast("Any", validator)
    if not v.is_type(instance, "object"):
        return
    members = cast("dict[str, object]", instance)
    evaluated = _evaluated_keys(validator, instance, schema)
    unevaluated_keys = []
    for key in members:
        if key not in evaluated:
            for _ in v.descend(members[key], unevaluated, path=key, schema_path=key):
                unevaluated_keys.append(key)  # noqa: PERF401
    if unevaluated_keys:
        if unevaluated is False:
            listed, verb = extras_msg(sorted(unevaluated_keys, key=str))
            yield ValidationError(
                f"Unevaluated properties are not allowed ({listed} {verb} unexpected)"
            )
        else:
            listed, verb = extras_msg(unevaluated_keys)
            yield ValidationError(
                f"Unevaluated properties are not valid under the given schema ({listed} {verb} unevaluated and invalid)"
            )


def _evolve(self: object, **changes: object) -> object:
    """``Validator.evolve`` with the same keyword set kept in a subschema that names its own ``$schema``."""
    me = cast("Any", self)
    kwargs: dict[str, Any] = dict(changes)
    cls = type(me)
    schema = kwargs.setdefault("schema", me.schema)
    new_cls = with_rust_patterns(validator_for(schema, default=cls))
    for field in attrs.fields(cls):
        if field.init:
            kwargs.setdefault(str(field.alias), getattr(me, field.name))
    return new_cls(**kwargs)


@cache
def with_rust_patterns(cls: type[Any]) -> type[Any]:
    """``cls`` (a ``jsonschema`` validator class) with the keywords that take a regex matched by pydantic's engine."""
    if getattr(cls, "_rust_patterns", False):
        return cls
    keywords = {
        "pattern": _pattern,
        "patternProperties": _pattern_properties,
        "additionalProperties": _additional_properties,
        "unevaluatedProperties": _unevaluated_properties,
    }
    # Only the keywords the draft has, and `unevaluatedProperties` only where it is the 2020-12 one: draft 2019-09's
    # walk follows `$recursiveRef`, which the copy below does not, so that draft keeps jsonschema's own.
    if (
        cls.VALIDATORS.get("unevaluatedProperties")
        is not _keywords.unevaluatedProperties
    ):
        del keywords["unevaluatedProperties"]
    extended = extend(cls, {k: f for k, f in keywords.items() if k in cls.VALIDATORS})
    # Not a subclass: jsonschema replaces `evolve` on any subclass of one of its validators, and warns.
    extended.evolve = _evolve  # type: ignore[method-assign]
    extended._rust_patterns = True  # type: ignore[attr-defined]
    return extended


__all__ = [
    "SCHEMA_DATA_KEYWORDS",
    "SCHEMA_NAME_MAPS",
    "PatternTable",
    "matches",
    "schema_patterns",
    "using",
    "with_rust_patterns",
]
