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
  process-wide cache bounded by what they hold, ``_CACHE_BUDGET_MIB``. Each program is charged the growth of the
  process's resident size when it was compiled (the larger of that and what the pattern cost the first time, because
  pydantic-core keeps a small cache of its own that makes a recompile look free), at most ``_MAX_ENTRY_MIB``, the
  engine's own per-pattern limit. A count bound thrashed, and so did a plain LRU: a working set a little over the
  budget, used in a cycle, hit 0%. The cache keeps a protected segment that a cycle cannot flush (see ``_SizedCache``),
  so most of a too-large set still hits. A tool whose own patterns outweigh the whole budget is refused up front ("too
  many large patterns"): it would compile them again on every call. Measured: 64 distinct ``.{10400}``-class patterns
  matched against long text held about 1.1 GiB of resident memory in this process, because matching grows each
  program's caches past its compile size. The figure to plan with is the budget plus that growth plus pydantic-core's
  own cache of about 32 to 63 recent programs (up to 12 MiB each), which this module does not bound. An evicted pattern
  costs a recompile, never a different verdict.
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
_MAX_ENTRY_MIB: Final = 12.0
_MIN_ENTRY_MIB: Final = 0.01
_MAX_LOGGED: Final = 4096
_MAX_REMEMBERED: Final = 4096
# Time-based estimate, used only where the process cannot report its resident size (not Linux).
_MIB_PER_SECOND: Final = 330.0
# The share of the budget a new entry must earn its way out of (see ``_SizedCache``).
_PROBATION_SHARE: Final = 0.25

# What the engine says when a pattern compiles to more than its size limit.
_TOO_LARGE_TEXT: Final = "size limit"


def _resident_mib() -> float | None:
    try:
        with open("/proc/self/statm", encoding="ascii") as statm:
            return int(statm.read().split()[1]) * 4096 / 2**20
    except (OSError, ValueError, IndexError):
        return None


# Replaced by tests, which cannot depend on how much memory a host's allocator happens to hand back.
_resident: Callable[[], float | None] = _resident_mib
_clock: Callable[[], float] = time.perf_counter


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
# What each pattern cost the first time it was compiled: pydantic-core keeps its own small cache of recent
# programs, so a recompile right after an eviction can look free. The larger of the two is charged.
_remembered: OrderedDict[str, float] = OrderedDict()
_remembered_lock = threading.Lock()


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


def _charge(pattern: str, measured: float) -> float:
    """The MiB to charge for ``pattern``: what this compile cost or what the first one did, whichever is larger."""
    with _remembered_lock:
        before = _remembered.get(pattern, 0.0)
        weight = max(measured, before)
        _remembered[pattern] = weight
        _remembered.move_to_end(pattern)
        if len(_remembered) > _MAX_REMEMBERED:
            _remembered.popitem(last=False)
    return max(_MIN_ENTRY_MIB, min(weight, _MAX_ENTRY_MIB))


def _compile(pattern: str) -> tuple[Program, float]:
    """The program for ``pattern`` and the MiB it holds, measured as the growth of the process's resident size."""
    resident_before = _resident()
    started = _clock()
    try:
        program: Program = SchemaValidator(core_schema.str_schema(pattern=pattern))
    except SchemaError as error:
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
        return fallback, _MIN_ENTRY_MIB
    resident_after = _resident()
    if resident_before is None or resident_after is None:
        measured = (_clock() - started) * _MIB_PER_SECOND
    else:
        measured = max(resident_after - resident_before, 0.0)
    return program, _charge(pattern, measured)


class _SizedCache:
    """Compiled programs bounded by the MiB they hold, with a scan-resistant eviction order.

    A plain LRU hits 0% on a working set a little larger than its budget that is used in a cycle: each entry is
    evicted just before it is needed again. Here the budget is split into a protected segment (most of it) and a
    probation segment. A new entry goes to the protected segment while it has room, and to probation when it has
    none; a probation entry moves to the protected segment only when it is used again. So a cycle larger than the
    budget finds its first entries still in the protected segment and misses only on the rest, and a working set
    that fits stays whole.
    """

    def __init__(self, budget_mib: float) -> None:
        self._protected_cap = budget_mib * (1 - _PROBATION_SHARE)
        self._probation_cap = budget_mib * _PROBATION_SHARE
        self._probation: OrderedDict[str, tuple[Program, float]] = OrderedDict()
        self._protected: OrderedDict[str, tuple[Program, float]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    @staticmethod
    def _held(segment: OrderedDict[str, tuple[Program, float]]) -> float:
        return sum(weight for _, weight in segment.values())

    @property
    def held_mib(self) -> float:
        return self._held(self._probation) + self._held(self._protected)

    def _fit(self) -> None:
        held = self._held(self._protected)
        while held > self._protected_cap and len(self._protected) > 1:
            _, (_, evicted) = self._protected.popitem(last=False)
            held -= evicted
        held = self._held(self._probation)
        while held > self._probation_cap and len(self._probation) > 1:
            _, (_, evicted) = self._probation.popitem(last=False)
            held -= evicted

    def get(self, pattern: str) -> Program:
        with self._lock:
            entry = self._protected.get(pattern)
            if entry is not None:
                self._protected.move_to_end(pattern)
                self.hits += 1
                return entry[0]
            entry = self._probation.pop(pattern, None)
            if entry is not None:
                self._protected[pattern] = entry
                self._fit()
                self.hits += 1
                return entry[0]
        program, weight = _compile(pattern)
        with self._lock:
            self.misses += 1
            if pattern not in self._protected and pattern not in self._probation:
                if self._held(self._protected) + weight <= self._protected_cap:
                    self._protected[pattern] = (program, weight)
                else:
                    self._probation[pattern] = (program, weight)
                    self._fit()
        return program

    def weight(self, pattern: str) -> float:
        with self._lock:
            entry = self._protected.get(pattern) or self._probation.get(pattern)
        if entry is not None:
            return entry[1]
        with _remembered_lock:
            return _remembered.get(pattern, _MIN_ENTRY_MIB)

    def clear(self) -> None:
        with self._lock:
            self._probation.clear()
            self._protected.clear()
            self.hits = self.misses = 0

    def __len__(self) -> int:
        return len(self._probation) + len(self._protected)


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


class PatternBudget:
    """The patterns of one tool's schema, added up: a schema whose own patterns are heavier than the whole cache
    cannot be served from it, so it would pay to compile them again on every call."""

    def __init__(self) -> None:
        self._seen: set[str] = set()
        self._total = 0.0

    def add(self, pattern: str) -> str | None:
        """Why this pattern, or the total with it, cannot be read faithfully, or ``None``."""
        if (reason := check_pattern(pattern)) is not None:
            return reason
        if pattern not in self._seen:
            self._seen.add(pattern)
            self._total += _cache.weight(pattern)
            if self._total > _CACHE_BUDGET_MIB:
                return "too many large patterns"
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
