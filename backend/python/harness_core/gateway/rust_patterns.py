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
from functools import cache, lru_cache
from typing import TYPE_CHECKING, Any, Protocol, cast

import attrs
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
        # Python's `re` read it (the schema passed check_schema) but the Rust engine cannot (a lookaround, a
        # backreference): it cannot be judged the way the models judge it, so this one pattern is not enforced
        # here. Every other keyword still is, and the tool's own checks still run behind the gateway.
        _log.warning(
            "gateway.pattern_unsupported", extra={"pattern_length": len(pattern)}
        )
        return None


def matches(pattern: str, text: str) -> bool:
    """Whether ``pattern`` matches somewhere in ``text``, as pydantic's ``str_schema(pattern=...)`` reads it."""
    program = _compiled(pattern)
    if program is None:
        return True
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
    extended = extend(
        cls,
        {
            "pattern": _pattern,
            "patternProperties": _pattern_properties,
            "additionalProperties": _additional_properties,
        },
    )
    # Not a subclass: jsonschema replaces `evolve` on any subclass of one of its validators, and warns.
    extended.evolve = _evolve  # type: ignore[method-assign]
    extended._rust_patterns = True  # type: ignore[attr-defined]
    return extended


__all__ = ["matches", "with_rust_patterns"]
