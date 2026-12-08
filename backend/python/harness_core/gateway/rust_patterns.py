"""A tool schema's ``pattern`` matched with the regex engine pydantic uses (G-148).

A tool's argument schema is read by this gateway with ``jsonschema`` and, behind it, by pydantic (and zod) models.
Python's ``re`` and the Rust ``regex`` crate behind pydantic-core read some patterns differently (``$`` also
matches before a final newline in Python only; ``\\s`` differs on a few code points), so an argument one accepted
the other refused. The gateway therefore matches ``pattern`` and ``patternProperties`` keys with pydantic-core's
own engine: ``str_schema(pattern=...)`` searches the text, as ``jsonschema`` does, so the verdicts are the models'.

The schema is not rewritten. ``jsonschema`` keeps resolving ``$ref`` and ``$dynamicRef`` as it always did, and a
message shows the author's pattern untouched.
"""

from __future__ import annotations

import logging
import re
from functools import cache, lru_cache
from typing import TYPE_CHECKING, Any, Protocol, cast

import attrs
from jsonschema._utils import extras_msg, is_valid
from jsonschema.exceptions import ValidationError
from jsonschema.validators import extend, validator_for
from pydantic_core import SchemaError, SchemaValidator, core_schema
from pydantic_core import ValidationError as _PydanticValidationError

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping


_log = logging.getLogger(__name__)


class _Validator(Protocol):
    """What the keyword functions use of a ``jsonschema`` validator."""

    schema: object

    def is_type(self, instance: object, type: str) -> bool: ...  # noqa: A002

    def descend(
        self,
        instance: object,
        schema: object,
        path: object = None,
        schema_path: object = None,
    ) -> Iterator[ValidationError]: ...


_PATTERN_CACHE = 1024


@lru_cache(maxsize=_PATTERN_CACHE)
def _compiled(pattern: str) -> SchemaValidator | None:
    try:
        return SchemaValidator(core_schema.str_schema(pattern=pattern))
    except SchemaError:
        return None


@lru_cache(maxsize=_PATTERN_CACHE)
def _fallback(pattern: str) -> re.Pattern[str] | None:
    """The pattern in Python's ``re``, for what the Rust engine cannot compile (a lookaround, a backreference)."""
    try:
        program = re.compile(pattern)
    except re.error:
        _log.warning(
            "gateway.pattern_uncompilable", extra={"pattern_length": len(pattern)}
        )
        return None
    _log.warning("gateway.pattern_unsupported", extra={"pattern_length": len(pattern)})
    return program


def matches(pattern: str, text: str) -> bool:
    """Whether ``pattern`` matches somewhere in ``text``, as pydantic's ``str_schema(pattern=...)`` reads it.

    A pattern the Rust engine cannot compile is matched with Python's ``re``, as this gateway always did, and logged.
    Only a pattern that neither engine compiles is not enforced (logged too): it cannot be judged at all.
    """
    program = _compiled(pattern)
    if program is None:
        fallback = _fallback(pattern)
        return True if fallback is None else fallback.search(text) is not None
    try:
        program.validate_python(text)
    except _PydanticValidationError:
        return False
    return True


def _pattern(
    validator: _Validator, pattern: object, instance: object, schema: object
) -> Iterator[ValidationError]:
    if validator.is_type(instance, "string") and not matches(
        str(pattern), str(instance)
    ):
        yield ValidationError(f"{instance!r} does not match {pattern!r}")


def _pattern_properties(
    validator: _Validator, patterns: object, instance: object, schema: object
) -> Iterator[ValidationError]:
    if not validator.is_type(instance, "object"):
        return
    for pattern, subschema in cast("dict[str, object]", patterns).items():
        for key, value in cast("dict[str, object]", instance).items():
            if matches(pattern, key):
                yield from validator.descend(
                    value, subschema, path=key, schema_path=pattern
                )


def _additional_properties(
    validator: _Validator,
    additional: object,
    instance: object,
    schema: Mapping[str, object],
) -> Iterator[ValidationError]:
    if not validator.is_type(instance, "object"):
        return
    members = cast("dict[str, object]", instance)
    known = cast("dict[str, object]", schema.get("properties", {}))
    patterns = list(cast("dict[str, object]", schema.get("patternProperties", {})))
    extras = [
        key
        for key in members
        if key not in known and not any(matches(p, key) for p in patterns)
    ]
    if validator.is_type(additional, "object"):
        for extra in extras:
            yield from validator.descend(members[extra], additional, path=extra)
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


def _evaluated_keys(
    validator: _Validator, instance: object, schema: object
) -> list[str]:
    """The property names ``schema`` evaluates, as ``jsonschema._utils.find_evaluated_property_keys_by_schema``
    finds them, but with ``patternProperties`` keys matched by ``matches``. Keep in step with jsonschema 4.26 (the
    differential test in test_g148 compares the two)."""
    if validator.is_type(schema, "boolean"):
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
    if properties is not None and validator.is_type(properties, "object"):
        keys += properties.keys() & members.keys()
    for keyword in ("additionalProperties", "unevaluatedProperties"):
        subschema = node.get(keyword)
        if subschema is not None:
            keys += (
                key
                for key, value in members.items()
                if is_valid(validator.descend(value, subschema))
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
            if is_valid(validator.descend(instance, subschema)):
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
    validator: _Validator,
    unevaluated: object,
    instance: object,
    schema: object,
) -> Iterator[ValidationError]:
    if not validator.is_type(instance, "object"):
        return
    members = cast("dict[str, object]", instance)
    evaluated = _evaluated_keys(validator, instance, schema)
    unevaluated_keys = []
    for key in members:
        if key not in evaluated:
            for _ in validator.descend(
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


def _evolve(self: _Validator, **changes: object) -> _Validator:
    """``Validator.evolve`` with the same keyword set kept in a subschema that names its own ``$schema``."""
    kwargs: dict[str, Any] = dict(changes)
    cls = type(self)
    schema = kwargs.setdefault("schema", self.schema)
    new_cls = with_rust_patterns(validator_for(schema, default=cast("Any", cls)))
    for field in attrs.fields(cast("Any", cls)):
        if field.init:
            kwargs.setdefault(str(field.alias), getattr(self, field.name))
    return cast("_Validator", new_cls(**kwargs))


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
    # Only the keywords the draft has: `unevaluatedProperties` must not start to apply in draft-07.
    extended = extend(cls, {k: f for k, f in keywords.items() if k in cls.VALIDATORS})
    # Not a subclass: jsonschema replaces `evolve` on any subclass of one of its validators, and warns.
    extended.evolve = _evolve  # type: ignore[method-assign]
    extended._rust_patterns = True  # type: ignore[attr-defined]
    return extended


__all__ = ["matches", "with_rust_patterns"]
