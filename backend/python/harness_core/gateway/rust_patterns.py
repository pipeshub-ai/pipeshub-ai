"""A tool schema's ``pattern`` matched with the regex engine pydantic uses (G-148).

A tool's argument schema is read by this gateway with ``jsonschema`` and, behind it, by pydantic (and zod) models.
Python's ``re`` and the Rust ``regex`` crate behind pydantic-core read some patterns differently (``$`` also
matches before a final newline in Python only; ``\\s`` differs on a few code points), so an argument one accepted
the other refused. The gateway therefore matches ``pattern`` and ``patternProperties`` keys with pydantic-core's
own engine: ``str_schema(pattern=...)`` searches the text, as ``jsonschema`` does, so the verdicts are the models'.

The schema is not rewritten. ``jsonschema`` keeps resolving ``$ref`` and ``$dynamicRef`` as it always did, and a
message shows the author's pattern untouched.

What is not pydantic's reading, on purpose:

* A pattern the Rust engine cannot express (a lookaround, a backreference, ``\\Z``) is matched with Python's ``re``,
  as this gateway did before, and logged once with the tool's name. Python's ``$`` then still matches before a
  final newline for that pattern, which zod refuses; no first-party schema uses such a pattern.
* A pattern the Rust engine refuses for size (a bound in the thousands on ``\\w``, ``.`` or ``\\p{L}`` compiles
  past its 10 MiB limit), or one neither engine can compile, makes the tool's schema unreadable: ``matches`` raises
  ``PatternUnreadable`` and ``arguments.ArgumentCheck`` refuses the tool. Python's ``re`` would accept a final
  newline there, can backtrack without bound, and does not read ``\\p{L}`` at all.
* A schema with a ``$ref`` that does not resolve (remote ones are never fetched) is refused for every call, decided once
  when it is compiled (``arguments.ArgumentCheck``): validation a call could switch off by reaching the broken
  branch would protect nothing. That check resolves every reference once, on the first call to the tool; a schema
  with thousands of anchors pays for it then (seconds), not on later calls.
* Compiled Rust patterns are held for one check (so a pattern met in every item of an array compiles once) and in a
  process-wide cache that is bounded by an estimate of their size, ``_CACHE_BUDGET_MIB``. The estimate charges each
  program ``_MIB_PER_SECOND`` for the time its compile took (about 8 MiB for 24 ms; ASCII patterns compile in under a
  millisecond and cost almost nothing), at most ``_MAX_ENTRY_MIB``, the engine's own per-pattern limit. A count bound
  thrashed: one check that cycled through more patterns than the cap recompiled every one. Measured: 64 distinct
  ``.{10485}`` patterns matched against long text held about 1.1 GiB of resident memory, because matching grows each
  program's caches past its compile size, so the budget is an estimate and the resident figure is larger. An evicted
  pattern costs a recompile, never a different verdict.
* Draft 2019-09 has its own copy of jsonschema's ``unevaluatedProperties`` walk (it follows ``$recursiveRef``), with
  ``patternProperties`` keys matched by the same engine; draft-07 has no such keyword.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cache
from typing import TYPE_CHECKING, Any, Final, cast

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

_CACHE_BUDGET_MIB: Final = 512.0
_MIB_PER_SECOND: Final = 330.0
_MAX_ENTRY_MIB: Final = 12.0
_MIN_ENTRY_MIB: Final = 0.01
_MAX_LOGGED: Final = 4096

# What the engine says when a pattern compiles to more than its size limit.
_TOO_LARGE_TEXT: Final = "size limit"

_clock: Callable[[], float] = (
    time.perf_counter
)  # replaced by tests, which cannot depend on how fast a host is


class PatternUnreadable(Exception):
    """A pattern no engine can read faithfully: the tool's schema cannot be checked."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class _Unreadable:
    reason: str


Program = SchemaValidator | re.Pattern[str] | _Unreadable

_tool: ContextVar[str] = ContextVar("rust_patterns_tool", default="")
_memo: ContextVar[dict[str, Program] | None] = ContextVar(
    "rust_patterns_memo", default=None
)
_logged: set[str] = set()


@contextmanager
def using(tool: str) -> Iterator[None]:
    """One check of ``tool``'s arguments: a pattern is compiled at most once inside it, and its log lines name the
    tool."""
    names = _tool.set(tool)
    memo = _memo.set({})
    try:
        yield
    finally:
        _memo.reset(memo)
        _tool.reset(names)


def _once(event: str, pattern: str) -> None:
    key = f"{event}:{pattern}"
    if key in _logged:
        return
    if len(_logged) >= _MAX_LOGGED:
        _logged.clear()
    _logged.add(key)
    _log.warning(
        event, extra={"tool_name": _tool.get(), "pattern_length": len(pattern)}
    )


def _compile(pattern: str) -> tuple[Program, float]:
    """The program for ``pattern`` and the estimated MiB it holds."""
    started = _clock()
    try:
        program: Program = SchemaValidator(core_schema.str_schema(pattern=pattern))
    except SchemaError as error:
        spent = _clock() - started
        if _TOO_LARGE_TEXT in str(error):
            return _Unreadable("pattern too large"), _MIN_ENTRY_MIB
        try:
            fallback = re.compile(pattern)
        except (re.error, ValueError, OverflowError, RecursionError):
            _once("gateway.pattern_uncompilable", pattern)
            return _Unreadable(
                "pattern is not a valid regular expression"
            ), _MIN_ENTRY_MIB
        _once("gateway.pattern_unsupported", pattern)
        return fallback, max(
            _MIN_ENTRY_MIB, min(spent * _MIB_PER_SECOND, _MAX_ENTRY_MIB)
        )
    spent = _clock() - started
    return program, max(_MIN_ENTRY_MIB, min(spent * _MIB_PER_SECOND, _MAX_ENTRY_MIB))


class _SizedCache:
    """An LRU of compiled programs bounded by the estimated MiB they hold, not by how many there are."""

    def __init__(self, budget_mib: float) -> None:
        self._budget = budget_mib
        self._entries: OrderedDict[str, tuple[Program, float]] = OrderedDict()
        self._held = 0.0
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, pattern: str) -> Program:
        with self._lock:
            found = self._entries.get(pattern)
            if found is not None:
                self._entries.move_to_end(pattern)
                self.hits += 1
                return found[0]
        program, weight = _compile(pattern)
        with self._lock:
            self.misses += 1
            if pattern not in self._entries:
                self._entries[pattern] = (program, weight)
                self._held += weight
                while self._held > self._budget and len(self._entries) > 1:
                    _, (_, evicted) = self._entries.popitem(last=False)
                    self._held -= evicted
        return program

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._held = 0.0
            self.hits = self.misses = 0

    @property
    def held_mib(self) -> float:
        return self._held

    def __len__(self) -> int:
        return len(self._entries)


_cache = _SizedCache(_CACHE_BUDGET_MIB)


def _program(pattern: str) -> Program:
    memo = _memo.get()
    if memo is not None and pattern in memo:
        return memo[pattern]
    program = _cache.get(pattern)
    if memo is not None:
        memo[pattern] = program
    return program


def check_pattern(pattern: str) -> str | None:
    """Why no engine can read ``pattern`` faithfully, or ``None``."""
    program = _program(pattern)
    return program.reason if isinstance(program, _Unreadable) else None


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


def unreadable_pattern(schema: object) -> str | None:
    """The first reason a pattern in ``schema`` cannot be read faithfully, or ``None``."""
    for pattern in dict.fromkeys(schema_patterns(schema)):
        if (reason := check_pattern(pattern)) is not None:
            return reason
    return None


def matches(pattern: str, text: str) -> bool:
    """Whether ``pattern`` matches somewhere in ``text``, as pydantic's ``str_schema(pattern=...)`` reads it.

    Raises ``PatternUnreadable`` for a pattern no engine can read faithfully (see the module docstring).
    """
    program = _program(pattern)
    if isinstance(program, _Unreadable):
        raise PatternUnreadable(program.reason)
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
