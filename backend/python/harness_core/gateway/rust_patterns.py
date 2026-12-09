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
  process-wide cache bounded by what they hold, ``_CACHE_BUDGET_MIB``, and by their number, ``_MAX_ENTRIES``. What a
  program holds is not measured: it is worked out from the pattern alone (``pattern_cost``), so the same schema is
  accepted or refused alike by every replica and whatever else the process is doing. A tool whose own patterns
  add up to more than the whole budget is refused up front ("too many large patterns"): it would compile them again
  on every call. The cache is a segmented LRU (see ``_SizedCache``): a working set a little over the budget, used
  in a cycle, still mostly hits, which a plain LRU does not. The figure to plan with is the budget plus pydantic-core's
  own cache of about 32 to 63 recent programs (up to 12 MiB each), which this module does not bound. An evicted
  pattern costs a recompile, never a different verdict.
* Draft 2019-09 has its own copy of jsonschema's ``unevaluatedProperties`` walk (it follows ``$recursiveRef``), with
  ``patternProperties`` keys matched by the same engine; draft-07 has no such keyword.
"""

from __future__ import annotations

import logging
import re
import threading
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

from harness_core.gateway.pattern_cost import estimate_bytes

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
_MAX_ENTRY_MIB: Final = 16.0
_MIN_ENTRY_MIB: Final = 0.01
_MAX_ENTRIES: Final = 8192
_MAX_LOGGED: Final = 4096
# The share of the budget kept for patterns that have been used more than once (see ``_SizedCache``).
_PROTECTED_SHARE: Final = 0.75

# What the engine says when a pattern compiles to more than its size limit.
_TOO_LARGE_TEXT: Final = "size limit"


def weight_mib(pattern: str) -> float:
    """The MiB charged for holding ``pattern``'s program: a function of the pattern and nothing else."""
    estimate = estimate_bytes(pattern) / 2**20
    return max(_MIN_ENTRY_MIB, min(estimate, _MAX_ENTRY_MIB))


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
_logged: OrderedDict[str, None] = OrderedDict()
_logged_lock = threading.Lock()


@contextmanager
def using(tool: str) -> Iterator[None]:
    """One check of ``tool``'s arguments: a pattern is looked up in the cache at most once inside it, and its log
    lines name the tool. Nested, it shares the outer check's memo: the walk that reads a schema and the validation
    that follows it are one check, so the second reading of a pattern is not counted as a reuse."""
    names = _tool.set(tool)
    outer = _memo.get()
    memo = _memo.set({} if outer is None else outer)
    try:
        yield
    finally:
        _memo.reset(memo)
        _tool.reset(names)


def _once(event: str, pattern: str) -> None:
    key = f"{event}:{pattern}"
    with _logged_lock:
        if key in _logged:
            return
        _logged[key] = None
        if len(_logged) > _MAX_LOGGED:
            _logged.popitem(last=False)
    _log.warning(
        event, extra={"tool_name": _tool.get(), "pattern_length": len(pattern)}
    )


def _compile(pattern: str) -> Program:
    """The program for ``pattern``: pydantic-core's, Python's for what Rust cannot express, or a refusal."""
    try:
        return SchemaValidator(core_schema.str_schema(pattern=pattern))
    except SchemaError as error:
        if _TOO_LARGE_TEXT in str(error):
            return _Unreadable("pattern too large")
        try:
            fallback = re.compile(pattern)
        except (re.error, ValueError, OverflowError, RecursionError):
            _once("gateway.pattern_uncompilable", pattern)
            return _Unreadable("pattern is not a valid regular expression")
        _once("gateway.pattern_unsupported", pattern)
        return fallback


class _SizedCache:
    """Compiled programs bounded by the MiB they are charged (``weight_mib``), as a segmented LRU.

    A plain LRU hits 0% on a working set a little larger than its budget that is used in a cycle: each entry is
    evicted just before it is needed again. Here the budget is split into a protected segment (most of it) and a
    probation segment. A new entry is admitted to the protected segment while it has room and to probation when it
    has none. A hit in probation moves the entry to the protected segment, and the protected entry that no longer
    fits is *demoted* to the recent end of probation, not evicted; only probation evicts, oldest first. So a cycle
    larger than the budget finds its first entries still protected and misses only on the rest, and a working set
    that fits stays whole. The number of entries is bounded too, so cheap patterns cannot fill memory one by one.
    """

    def __init__(self, budget_mib: float, max_entries: int) -> None:
        self._budget = budget_mib
        self._protected_cap = budget_mib * _PROTECTED_SHARE
        self._max_entries = max_entries
        self._probation: OrderedDict[str, tuple[Program, float]] = OrderedDict()
        self._protected: OrderedDict[str, tuple[Program, float]] = OrderedDict()
        self._protected_held = 0.0
        self._probation_held = 0.0
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    @property
    def held_mib(self) -> float:
        return self._protected_held + self._probation_held

    def _demote(self) -> None:
        while self._protected_held > self._protected_cap and len(self._protected) > 1:
            pattern, entry = self._protected.popitem(last=False)
            self._protected_held -= entry[1]
            self._probation[pattern] = entry
            self._probation_held += entry[1]

    def _evict(self) -> None:
        while self.held_mib > self._budget and self._probation:
            _, (_, weight) = self._probation.popitem(last=False)
            self._probation_held -= weight
        while len(self._protected) + len(self._probation) > self._max_entries:
            if self._probation:
                _, (_, weight) = self._probation.popitem(last=False)
                self._probation_held -= weight
            else:
                _, (_, weight) = self._protected.popitem(last=False)
                self._protected_held -= weight

    def get(self, pattern: str) -> Program:
        with self._lock:
            entry = self._protected.get(pattern)
            if entry is not None:
                self._protected.move_to_end(pattern)
                self.hits += 1
                return entry[0]
            entry = self._probation.pop(pattern, None)
            if entry is not None:
                self._probation_held -= entry[1]
                self._protected[pattern] = entry
                self._protected_held += entry[1]
                self._demote()
                self._evict()
                self.hits += 1
                return entry[0]
        program = _compile(pattern)
        weight = weight_mib(pattern)
        with self._lock:
            self.misses += 1
            if pattern not in self._protected and pattern not in self._probation:
                if self._protected_held + weight <= self._protected_cap:
                    self._protected[pattern] = (program, weight)
                    self._protected_held += weight
                else:
                    self._probation[pattern] = (program, weight)
                    self._probation_held += weight
                self._evict()
        return program

    def clear(self) -> None:
        with self._lock:
            self._probation.clear()
            self._protected.clear()
            self._protected_held = self._probation_held = 0.0
            self.hits = self.misses = 0

    def __len__(self) -> int:
        return len(self._probation) + len(self._protected)


_cache = _SizedCache(_CACHE_BUDGET_MIB, _MAX_ENTRIES)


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
    cannot be served from it, so it would pay to compile them again on every call. The verdict is a function of
    the schema's patterns alone (``weight_mib``), and is reached before any of them is compiled."""

    def __init__(self) -> None:
        self._seen: set[str] = set()
        self._total = 0.0

    def add(self, pattern: str) -> str | None:
        """Why this pattern, or the total with it, cannot be read faithfully, or ``None``."""
        if pattern not in self._seen:
            self._seen.add(pattern)
            self._total += weight_mib(pattern)
            if self._total > _CACHE_BUDGET_MIB:
                return "too many large patterns"
        return check_pattern(pattern)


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
