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
  branch would protect nothing. That check resolves every reference once, on the first call to the tool; a schema
  with thousands of anchors pays for it then (seconds), not on later calls.
* Compiled Rust patterns can be large (``.{10485}`` is about 10 MiB; the engine refuses more than 10 MiB per pattern),
  so they live in one process-wide LRU of ``_RUST_CACHE`` entries, about 0.7 GiB at worst. An evicted pattern costs
  a recompile (CPU, not memory, and never a different verdict). Every pattern the Rust engine can compile is matched
  by it, always: Python's ``re`` brings back ``$`` before a final newline and catastrophic backtracking
  (``^(a+)+$``), so it is only the fallback for what Rust cannot compile at all.
* Draft 2019-09 has its own copy of jsonschema's ``unevaluatedProperties`` walk (it follows ``$recursiveRef``), with
  ``patternProperties`` keys matched by the same engine; draft-07 has no such keyword.
"""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache, lru_cache
from typing import TYPE_CHECKING, Any, cast

import attrs
from jsonschema import _keywords, _legacy_keywords
from jsonschema._utils import extras_msg, is_valid
from jsonschema.exceptions import ValidationError
from jsonschema.validators import extend, validator_for
from pydantic_core import SchemaError, SchemaValidator, core_schema
from pydantic_core import ValidationError as _PydanticValidationError
from referencing.jsonschema import lookup_recursive_ref

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping


_log = logging.getLogger(__name__)


# Instances, not schema: a field called ``pattern`` in an example or a default is data.
SCHEMA_DATA_KEYWORDS = frozenset({"examples", "default", "const", "enum"})
# Keywords whose value maps a name the author chose to a subschema: ``pattern`` there is a field.
SCHEMA_NAME_MAPS = frozenset(
    {"properties", "$defs", "definitions", "dependentSchemas", "dependencies"}
)

_RUST_CACHE = 64

_tool: ContextVar[str] = ContextVar("rust_patterns_tool", default="")


@contextmanager
def using(tool: str) -> Iterator[None]:
    """Name the tool being checked, for the log lines of a pattern that has to be read by Python's ``re``."""
    token = _tool.set(tool)
    try:
        yield
    finally:
        _tool.reset(token)


@lru_cache(maxsize=_RUST_CACHE)
def _rust(pattern: str) -> SchemaValidator | None:
    try:
        return SchemaValidator(core_schema.str_schema(pattern=pattern))
    except SchemaError:
        return None


@lru_cache(maxsize=_RUST_CACHE)
def _python(pattern: str) -> re.Pattern[str] | None:
    """The pattern in Python's ``re``, for what the Rust engine cannot compile (a lookaround, a backreference, a
    compiled size over its limit)."""
    fields = {"tool_name": _tool.get(), "pattern_length": len(pattern)}
    try:
        program = re.compile(pattern)
    except (re.error, ValueError, OverflowError, RecursionError):
        _log.warning("gateway.pattern_uncompilable", extra=fields)
        return None
    _log.warning("gateway.pattern_unsupported", extra=fields)
    return program


def matches(pattern: str, text: str) -> bool:
    """Whether ``pattern`` matches somewhere in ``text``, as pydantic's ``str_schema(pattern=...)`` reads it."""
    program = _rust(pattern)
    if program is None:
        fallback = _python(pattern)
        return True if fallback is None else fallback.search(text) is not None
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


def _evaluated_keys_2019(
    validator: object, instance: object, schema: object
) -> list[str]:
    """Draft 2019-09's walk, as ``jsonschema._legacy_keywords.find_evaluated_property_keys_by_schema`` does it (it
    follows ``$recursiveRef`` and reads ``additionalProperties`` and ``unevaluatedProperties`` by their keys), with
    ``patternProperties`` keys matched by ``matches``."""
    v = cast("Any", validator)
    if v.is_type(schema, "boolean"):
        return []
    node = cast("dict[str, Any]", schema)
    members = cast("dict[str, Any]", instance)
    evolve = v.evolve
    keys: list[str] = []
    ref = node.get("$ref")
    if ref is not None:
        resolved = v._resolver.lookup(ref)
        keys.extend(
            _evaluated_keys_2019(
                evolve(schema=resolved.contents, _resolver=resolved.resolver),
                instance,
                resolved.contents,
            )
        )
    if "$recursiveRef" in node:
        resolved = lookup_recursive_ref(v._resolver)
        keys.extend(
            _evaluated_keys_2019(
                evolve(schema=resolved.contents, _resolver=resolved.resolver),
                instance,
                resolved.contents,
            )
        )
    for keyword in ("properties", "additionalProperties", "unevaluatedProperties"):
        if keyword in node:
            value = node[keyword]
            if v.is_type(value, "boolean") and value:
                keys += members.keys()
            elif v.is_type(value, "object"):
                keys += [key for key in value if key in members]
    if "patternProperties" in node:
        for key in members:
            for pattern in node["patternProperties"]:
                if matches(pattern, key):
                    keys.append(key)
    for name, subschema in node.get("dependentSchemas", {}).items():
        if name in members:
            keys += _evaluated_keys_2019(validator, instance, subschema)
    for keyword in ("allOf", "oneOf", "anyOf"):
        for subschema in node.get(keyword, []):
            if next(v.descend(instance, subschema), None) is None:
                keys += _evaluated_keys_2019(validator, instance, subschema)
    if "if" in node:
        if evolve(schema=node["if"]).is_valid(instance):
            keys += _evaluated_keys_2019(validator, instance, node["if"])
            if "then" in node:
                keys += _evaluated_keys_2019(validator, instance, node["then"])
        elif "else" in node:
            keys += _evaluated_keys_2019(validator, instance, node["else"])
    return keys


def _unevaluated_properties_by(
    walk: Callable[[object, object, object], list[str]],
) -> Callable[[object, object, object, object], Iterator[ValidationError]]:
    def keyword(
        validator: object, unevaluated: object, instance: object, schema: object
    ) -> Iterator[ValidationError]:
        v = cast("Any", validator)
        if not v.is_type(instance, "object"):
            return
        members = cast("dict[str, object]", instance)
        evaluated = walk(validator, instance, schema)
        unevaluated_keys = []
        for key in members:
            if key not in evaluated:
                for _ in v.descend(
                    members[key], unevaluated, path=key, schema_path=key
                ):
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

    return keyword


_unevaluated_properties = _unevaluated_properties_by(_evaluated_keys)
_unevaluated_properties_2019 = _unevaluated_properties_by(_evaluated_keys_2019)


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
    # Only the keywords the draft has. `unevaluatedProperties` is replaced by the copy of the walk that matches the
    # draft's own: 2020-12's, or 2019-09's (which follows `$recursiveRef`); draft-07 has none and must not get one.
    stock = cls.VALIDATORS.get("unevaluatedProperties")
    if stock is _legacy_keywords.unevaluatedProperties_draft2019:
        keywords["unevaluatedProperties"] = _unevaluated_properties_2019
    elif stock is not _keywords.unevaluatedProperties:
        del keywords["unevaluatedProperties"]
    extended = extend(cls, {k: f for k, f in keywords.items() if k in cls.VALIDATORS})
    # Not a subclass: jsonschema replaces `evolve` on any subclass of one of its validators, and warns.
    extended.evolve = _evolve  # type: ignore[method-assign]
    extended._rust_patterns = True  # type: ignore[attr-defined]
    return extended


__all__ = [
    "SCHEMA_DATA_KEYWORDS",
    "SCHEMA_NAME_MAPS",
    "matches",
    "using",
    "with_rust_patterns",
]
