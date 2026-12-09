"""A tool call's arguments checked against the tool's input schema at the gateway (C3.30, TG-05).

A schema that names no ``$schema`` is read as JSON Schema 2020-12, the dialect of the ``/pipeshub/tools`` files
(OWD-6); one that names another draft is read as that draft. Every error names the field, what is wrong and how to
fix it, so an engine corrects the call in one turn. A schema the validator cannot read is not a reason to refuse
the call: the tool's own checks still run behind the gateway.

The tools forgive what a model often sends, and so does this check, at any depth: ``null`` for an optional field
(read as absent), an enum value in other case or spacing (read as the member it names), and a number or boolean
sent as a string (``"5"``, ``"true"``: the MCP adapter and the connectors' Pydantic models coerce it). The check reads
the forgiven form; the tool still receives the arguments as sent.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, cast

from jsonschema import (
    Draft3Validator,
    Draft4Validator,
    Draft6Validator,
    Draft7Validator,
    Draft201909Validator,
    Draft202012Validator,
    FormatChecker,
    SchemaError,
)
from jsonschema import exceptions as _exceptions
from jsonschema.validators import validator_for
from jsonschema_specifications import REGISTRY as SPECIFICATIONS
from referencing import Resource
from referencing.exceptions import Unresolvable
from referencing.jsonschema import (
    DRAFT3,
    DRAFT4,
    DRAFT6,
    DRAFT7,
    DRAFT201909,
    DRAFT202012,
)

from harness_core.contracts.canonical_json import CanonicalJsonError, canonical_json
from harness_core.gateway.rust_patterns import (
    SCHEMA_DATA_KEYWORDS,
    SCHEMA_NAME_MAPS,
    PatternBudget,
    PatternUnreadable,
    using,
    with_rust_patterns,
)
from harness_core.tools.base import fuzzy_match_enum

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from jsonschema.exceptions import ValidationError
    from jsonschema.protocols import Validator
    from pydantic import JsonValue

    BestMatch = Callable[[Iterable[ValidationError]], ValidationError | None]

# Enough for a model to fix a call in one turn; a call with more is usually the wrong tool.
MAX_FIELD_ERRORS: Final = 8
_SHOWN_VALUE: Final = 60
_SHOWN_CHOICES: Final = 12
_DESCRIPTION_HINT: Final = 100

_WORDS: Final[Mapping[str, str]] = {
    "minimum": "at least",
    "exclusiveMinimum": "more than",
    "maximum": "at most",
    "exclusiveMaximum": "less than",
    "minLength": "at least",
    "maxLength": "at most",
    "minItems": "at least",
    "maxItems": "at most",
    "minProperties": "at least",
    "maxProperties": "at most",
}

_log = logging.getLogger(__name__)
_SCHEMA_FORMATS: Final = FormatChecker([f for f in FormatChecker.checkers if f != "regex"])
_INTEGER = re.compile(r"[+-]?\d+")
_best_match = cast("BestMatch", _exceptions.best_match)  # pyright: ignore[reportUnknownMemberType]


@dataclass(frozen=True, slots=True)
class FieldError:
    """One invalid argument: ``field`` is a dotted path (``filters.since``, ``items[2].name``); ``""`` is the
    arguments object itself."""

    field: str
    problem: str
    fix: str

    def as_json(self) -> dict[str, JsonValue]:
        return {"field": self.field, "problem": self.problem, "fix": self.fix}


def _path(parts: Iterable[str | int]) -> str:
    out = ""
    for part in parts:
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else part)
    return out


def _join(parent: str, child: str) -> str:
    return f"{parent}.{child}" if parent else child


def _shown(value: object) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= _SHOWN_VALUE else text[: _SHOWN_VALUE - 3] + "..."


def _json_type(value: object) -> str:
    match value:
        case None:
            return "null"
        case bool():
            return "boolean"
        case int():
            return "integer"
        case float():
            return "number"
        case str():
            return "string"
        case list():
            return "array"
        case dict():
            return "object"
        case _:
            return type(value).__name__


def _object(value: object) -> dict[str, object]:
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _items(value: object) -> list[object]:
    return cast("list[object]", value) if isinstance(value, list) else []


def _choices(values: Iterable[object]) -> str:
    listed = [_shown(v) for v in values]
    more = len(listed) - _SHOWN_CHOICES
    return ", ".join(listed[:_SHOWN_CHOICES]) + (f" (and {more} more)" if more > 0 else "")


def _property_hint(schema: Mapping[str, object], name: str) -> str:
    prop = _object(_object(schema.get("properties")).get(name))
    kind = prop.get("type")
    bits = [kind] if isinstance(kind, str) else []
    description = " ".join(str(prop.get("description", "")).split())
    if description:
        bits.append(description[:_DESCRIPTION_HINT])
    return f" ({': '.join(bits)})" if bits else ""


def _field_errors(error: ValidationError) -> list[FieldError]:
    """``required`` names every missing field at once; jsonschema reports each with the same instance."""
    if error.validator in ("anyOf", "oneOf") and error.context:
        deeper = _best_match(error.context)
        if deeper is not None:
            return _field_errors(deeper)
    schema = _object(error.schema)
    at = _path(cast("Iterable[str | int]", error.absolute_path))
    given = _object(error.instance)
    if error.validator == "required" and isinstance(error.instance, dict):
        return [
            FieldError(_join(at, str(name)), "is required", f"add `{name}`{_property_hint(schema, str(name))}")
            for name in _items(error.validator_value)
            if str(name) not in given
        ]
    return [_field_error(error, at, schema)]


def _field_error(error: ValidationError, at: str, schema: Mapping[str, object]) -> FieldError:
    keyword = str(error.validator)
    expected: object = error.validator_value
    value = cast("object", error.instance)
    word = _WORDS.get(keyword, "")
    match keyword:
        case "type":
            wanted = " or ".join(map(str, _items(expected))) or str(expected)
            return FieldError(at, f"must be {wanted}, not {_json_type(value)}", f"send {wanted}")
        case "enum":
            return FieldError(at, f"{_shown(value)} is not an allowed value", f"use one of: {_choices(_items(expected))}")
        case "const":
            return FieldError(at, f"must be {_shown(expected)}", f"send {_shown(expected)}")
        case "additionalProperties" | "unevaluatedProperties":
            allowed = sorted(_object(schema.get("properties")))
            extra = sorted(set(_object(value)) - set(allowed))
            name = extra[0] if extra else ""
            fix = f"remove `{name}`" + (f"; allowed: {', '.join(allowed)}" if allowed else "")
            return FieldError(_join(at, name), "is not an argument of this tool", fix)
        case "pattern":
            return FieldError(
                at, f"{_shown(value)} does not match the pattern {expected}", f"send a value matching {expected}"
            )
        case "format":
            return FieldError(at, f"{_shown(value)} is not a valid {expected}", f"send a valid {expected}")
        case "minLength" | "maxLength":
            return FieldError(
                at, f"must be {word} {expected} characters long", f"send a string {word} {expected} characters long"
            )
        case "minItems" | "maxItems":
            return FieldError(at, f"must have {word} {expected} items", f"send {word} {expected} items")
        case "minProperties" | "maxProperties":
            return FieldError(at, f"must have {word} {expected} fields", f"send {word} {expected} fields")
        case "minimum" | "exclusiveMinimum" | "maximum" | "exclusiveMaximum":
            return FieldError(at, f"{_shown(value)} is out of range", f"send a number {word} {expected}")
        case "multipleOf":
            return FieldError(at, f"{_shown(value)} is not a multiple of {expected}", f"send a multiple of {expected}")
        case "uniqueItems":
            return FieldError(at, "has repeated items", "send each item once")
        case "dependentRequired" | "dependencies":
            return FieldError(at, error.message, "add the arguments it names")
        case _:
            return FieldError(
                at, error.message, "read the tool's schema (`ph tools describe <tool>`) and send what it asks for"
            )


def _scalar(kinds: set[str], text: str) -> object:
    """``text`` as the number or boolean the schema wants, or ``text`` itself."""
    stripped = text.strip()
    if "integer" in kinds and _INTEGER.fullmatch(stripped):
        return int(stripped)
    if "number" in kinds:
        try:
            number = float(stripped)
        except ValueError:
            number = math.nan
        if math.isfinite(number):
            return number
    if "boolean" in kinds and stripped.lower() in ("true", "false"):
        return stripped.lower() == "true"
    return text


def _lenient(schema: Mapping[str, object], value: object) -> object:
    """``value`` as the tool will read it (the module docstring's list)."""
    kind = schema.get("type")
    kinds = {str(k) for k in _items(kind)} or {str(kind)}
    if isinstance(value, str) and "string" not in kinds:
        value = _scalar(kinds, value)
    members = _items(schema.get("enum"))
    if members and value not in members:
        matched = fuzzy_match_enum(value, [str(m) for m in members])
        value = value if matched is None else matched
    if isinstance(value, dict):
        properties = _object(schema.get("properties"))
        required = {str(name) for name in _items(schema.get("required"))}
        return {
            key: _lenient(_object(properties.get(key)), item)
            for key, item in _object(cast("object", value)).items()
            if item is not None or key in required
        }
    if isinstance(value, list):
        items = _object(schema.get("items"))
        return [_lenient(items, item) for item in _items(cast("object", value))]
    return value


_REFERENCES = ("$ref", "$dynamicRef")
_SHOWN_REF: Final = 120


@dataclass(frozen=True, slots=True)
class SchemaRefusal(FieldError):
    """A call refused because the tool's own argument schema cannot be read, not because of the arguments: nothing
    the caller sends can fix it."""


def _unreadable(why: str) -> SchemaRefusal:
    return SchemaRefusal(
        "",
        f"cannot be checked: the tool's argument schema cannot be read ({why})",
        "this is a fault in the tool's definition, not in the arguments: use another tool or tell an administrator",
    )


def _shown_reference(reference: str) -> str:
    return reference if len(reference) <= _SHOWN_REF else reference[:_SHOWN_REF] + "..."


_VALIDATORS_BY_SPECIFICATION: Final[dict[int, type]] = {
    id(DRAFT3): Draft3Validator,
    id(DRAFT4): Draft4Validator,
    id(DRAFT6): Draft6Validator,
    id(DRAFT7): Draft7Validator,
    id(DRAFT201909): Draft201909Validator,
    id(DRAFT202012): Draft202012Validator,
}
# Drafts that ignore every sibling of a `$ref` (jsonschema's `ignore_ref_siblings`; pinned by a test).
_REF_SIBLINGS_IGNORED: Final = frozenset({id(DRAFT3), id(DRAFT4), id(DRAFT6), id(DRAFT7)})
# The deepest schema (counting schemas, not data) and the deepest arguments for which a RecursionError is
# put down to the schema and not to the caller.
_MAX_SCHEMA_DEPTH: Final = 80
_NAME_MAPS: Final = SCHEMA_NAME_MAPS | {"patternProperties"}
_MAX_SHALLOW_ARGUMENTS: Final = 32
_MAX_REPORTED: Final = 1024
_reported: OrderedDict[str, None] = OrderedDict()
_reported_lock = threading.Lock()


def first_report(event: str, tool: str, reason: str = "") -> bool:
    """Whether ``event`` is new for ``tool`` and ``reason`` in this process (bounded: the oldest are forgotten, so a
    long-lived process reports again after ``_MAX_REPORTED`` others). Callers log when it says yes."""
    key = f"{event}:{tool}:{reason[:80]}"
    with _reported_lock:
        if key in _reported:
            return False
        _reported[key] = None
        if len(_reported) > _MAX_REPORTED:
            _reported.popitem(last=False)
    return True


def _report_once(event: str, tool: str, reason: str) -> None:
    """Log ``event`` once per tool and reason for the life of the process."""
    if first_report(event, tool, reason):
        _log.warning(event, extra={"tool_name": tool, "reason": reason[:80]})


def _depth(node: object, limit: int) -> int:
    """How deeply schemas nest in ``node``, counted without recursion and stopped just past ``limit``.

    Only schema positions count: a map of names to schemas (``properties``) is one step, not two, and what is data
    (``examples``, ``default``, ``const``, ``enum``) is not a schema and is not entered, however deep it is."""
    deepest = 0
    stack: list[tuple[object, int]] = [(node, 1)]
    while stack:
        current, level = stack.pop()
        if not isinstance(current, dict):
            continue
        deepest = max(deepest, level)
        if deepest > limit:
            return deepest
        for keyword, value in cast("dict[str, object]", current).items():
            if keyword in SCHEMA_DATA_KEYWORDS:
                continue
            if isinstance(value, dict):
                if keyword in _NAME_MAPS:
                    stack.extend((child, level + 1) for child in cast("dict[str, object]", value).values())
                else:
                    stack.append((value, level + 1))
            elif isinstance(value, list):
                stack.extend((child, level + 1) for child in cast("list[object]", value))
    return deepest


def _is_anchor_name(reference: str) -> bool:
    """Whether a ``$dynamicRef`` ends in a plain name (``#node``), which is looked up in the dynamic scope, and not in a
    JSON pointer (``#/$defs/node``), which is a ``$ref`` by another name."""
    fragment = reference.partition("#")[2]
    return bool(fragment) and not fragment.startswith("/")


def _data_depth(node: object, limit: int) -> int:
    """How deeply objects and lists nest in ``node``, counted without recursion and stopped just past ``limit``."""
    deepest = 0
    stack: list[tuple[object, int]] = [(node, 1)]
    while stack:
        current, level = stack.pop()
        if isinstance(current, dict):
            children: Iterable[object] = cast("dict[str, object]", current).values()
        elif isinstance(current, list):
            children = cast("list[object]", current)
        else:
            continue
        deepest = max(deepest, level)
        if deepest > limit:
            return deepest
        stack.extend((child, level + 1) for child in children if isinstance(child, dict | list))
    return deepest


def _draft_3_subschemas(contents: dict[str, Any]) -> list[dict[str, Any]]:
    """What draft 3 reads as schemas outside the usual places: ``extends``, ``disallow`` and ``type``."""
    found: list[dict[str, Any]] = []
    for keyword in ("extends", "disallow", "type"):
        value = contents.get(keyword)
        found.extend(item for item in (value if isinstance(value, list) else [value]) if isinstance(item, dict))
    return found


def _unreadable_reference(root: object, resolver: object, patterns: PatternBudget | None = None) -> str | None:
    """Why a reference or a pattern in the schema cannot be used, resolved as validation will resolve it, or ``None``.

    The walk is the library's: it visits the schema positions of each resource's own draft
    (``Resource.subresources``, and draft 3's ``extends``, ``disallow`` and ``type``), reads the keywords of that
    draft (not 2020-12's), rebases at each ``$id``/``id`` the draft recognises, and follows every reference it resolves
    into what it points at, so a reference into ``examples`` or ``$defs`` is checked too. A name that merely looks like
    a keyword (a property called ``$id``) is a name, not a schema. A reference that cannot resolve, that points at
    something that is not a schema, or that leads back to itself through references alone (``{"$ref": "#"}``, a
    ``$dynamicRef`` or ``$recursiveRef`` loop) is named here, once, instead of failing a call.

    A ``$dynamicRef`` to an anchor name is followed by structure, not by one resolution of it: which resource the
    anchor is found in depends on the path a call takes, so every resource it can be is walked where it stands (each
    with its own base), and the verdict depends on neither the path nor the order of the keys.
    """
    seen: set[tuple[int, str, int]] = set()
    acyclic: set[tuple[int, str]] = set()

    def keywords_of(resource: Any) -> Any:  # noqa: ANN401
        return _VALIDATORS_BY_SPECIFICATION.get(id(resource._specification), Draft202012Validator).VALIDATORS

    def next_target(contents: Any, keywords: Any) -> str | None:  # noqa: ANN401
        for keyword in _REFERENCES:
            target = contents.get(keyword)
            if keyword in keywords and isinstance(target, str):
                return target
        if "$recursiveRef" in keywords and "$recursiveRef" in contents:
            return "#"
        return None

    def cycles(contents: object, here: Any, keywords: Any, known: tuple[str, Any] | None) -> bool:  # noqa: ANN401
        """Whether following references from ``contents`` comes back to a node it already passed. A chain that has been
        followed to its end once is remembered, so a long run of references is read once, not once per link; the
        first link was resolved by the caller, who passes it in."""
        passed: dict[int, tuple[int, str]] = {}
        while isinstance(contents, dict) and (target := next_target(contents, keywords)) is not None:
            mark = (id(contents), str(getattr(here, "_base_uri", "")))
            if mark in acyclic:
                break
            if id(contents) in passed:
                return True
            passed[id(contents)] = mark
            if known is not None and known[0] == target:
                resolved = known[1]
            else:
                try:
                    resolved = here.lookup(target)
                except Unresolvable:
                    return False
            known = None
            contents, here = resolved.contents, resolved.resolver
        acyclic.update(passed.values())
        return False

    def walk(first: object, first_scope: Any) -> str | None:  # noqa: ANN401
        """Visit every reachable resource with an explicit stack: a long chain of references is data, and must not
        use up the call stack of a gateway whose tool schema is valid.

        A ``$dynamicRef`` to a name is then followed to every ``$dynamicAnchor`` of that name the walk has met, each
        read under the base of the reference (as the runtime does: it resolves the anchor's own references from where
        the ``$dynamicRef`` stands, unless the anchor has an ``$id``). That is a superset of what any one call
        reaches, so the verdict is the same for every path and every order of the keys."""
        anchors: dict[str, dict[int, Any]] = {}
        sites: dict[str, dict[tuple[int, str], Any]] = {}
        tried: set[tuple[str, int, int, str]] = set()
        def visit(resource: Any, here: Any) -> str | None:  # noqa: ANN401
            contents = resource.contents
            if not isinstance(contents, dict):
                return None
            # The same schema is read once per draft it is read as: a 2020-12 `$ref` into a draft-07 resource
            # sees keywords (`dependentSchemas`) that the draft-07 structural view of it ignores.
            mark = (id(contents), str(getattr(here, "_base_uri", "")), id(resource._specification))
            if mark in seen:
                return None
            seen.add(mark)
            anchor = contents.get("$dynamicAnchor")
            if id(resource._specification) == id(DRAFT202012) and isinstance(anchor, str):
                anchors.setdefault(anchor, {})[id(contents)] = resource
            keywords = keywords_of(resource)
            legacy_ref = "$ref" in contents and id(resource._specification) in _REF_SIBLINGS_IGNORED
            if not legacy_ref and patterns is not None:
                # The patterns are read where the references are: in the schema positions of each resource, and
                # in whatever a reference points at, so a pattern in `examples` that a `$ref` uses is checked and
                # one in an annotation (`x-doc`) that nothing uses is not.
                if "pattern" in keywords and isinstance(contents.get("pattern"), str) and (
                    why := patterns.add(contents["pattern"])
                ) is not None:
                    return why
                if "patternProperties" in keywords and isinstance(contents.get("patternProperties"), dict):
                    for name in contents["patternProperties"]:
                        if (why := patterns.add(name)) is not None:
                            return why
            known: tuple[str, Any] | None = None
            for keyword in _REFERENCES:
                target = contents.get(keyword)
                if keyword not in keywords or not isinstance(target, str):
                    continue
                shown = _shown_reference(target)
                try:
                    resolved = here.lookup(target)
                except Unresolvable:
                    return f"unresolvable reference {shown}"
                if not isinstance(resolved.contents, dict | bool):
                    return f"reference {shown} points at something that is not a schema"
                if legacy_ref and keyword == "$ref" and isinstance(contents.get("$id"), str):
                    # Draft 7 reads `$id` beside `$ref` as nothing; an enclosing 2020-12 reads it as a new base.
                    # Which of the two a call meets is the runtime's, so both must resolve.
                    rebased = here.in_subresource(DRAFT202012.create_resource(contents))
                    try:
                        rebased.lookup(target)
                    except Unresolvable:
                        return f"unresolvable reference {shown}"
                if known is None:
                    known = (target, resolved)
                if keyword == "$dynamicRef" and _is_anchor_name(target):
                    # Resolved above only to prove it exists: the anchor is walked where it is defined. The
                    # resource a qualified reference names (`other.json#node`) is walked as a `$ref` would.
                    sites.setdefault(target.partition("#")[2], {})[
                        (id(contents), str(getattr(here, "_base_uri", "")))
                    ] = here
                    resource_uri = target.partition("#")[0]
                    if not resource_uri:
                        continue
                    try:
                        resolved = here.lookup(resource_uri)
                    except Unresolvable:
                        return f"unresolvable reference {shown}"
                if isinstance(resolved.contents, dict):
                    pointed = Resource.from_contents(
                        resolved.contents, default_specification=resource._specification
                    )
                    pending.append((pointed, resolved.resolver))
            if (known is not None or "$recursiveRef" in contents) and cycles(contents, here, keywords, known):
                return f"reference {_shown_reference(next_target(contents, keywords) or '')} leads back to itself"
            subresources = list(resource.subresources())
            if "dependencies" in keywords and isinstance(contents.get("dependencies"), dict):
                # The library yields these only when the first value is a schema; a mixed map has schemas after a list.
                subresources += [
                    Resource.from_contents(value, default_specification=resource._specification)
                    for value in contents["dependencies"].values()
                    if isinstance(value, dict)
                ]
            if id(resource._specification) == id(DRAFT3):
                subresources += [
                    Resource.from_contents(value, default_specification=resource._specification)
                    for value in _draft_3_subschemas(contents)
                ]
            if legacy_ref:
                subresources = []
            # A draft-07 `dependencies` entry may be a list of names: not a schema, nothing to rebase or walk.
            pending.extend((sub, here.in_subresource(sub)) for sub in subresources if isinstance(sub.contents, dict))
            return None

        pending: list[tuple[Any, Any]] = [(first, first_scope)]
        while True:
            while pending:
                why = visit(*pending.pop())
                if why is not None:
                    return why
            for name, where in sites.items():
                for site_key, site in list(where.items()):
                    for anchor_key, anchor_resource in list(anchors.get(name, {}).items()):
                        pair = (name, site_key[0], anchor_key, site_key[1])
                        if pair in tried:
                            continue
                        tried.add(pair)
                        pending.append((anchor_resource, site.in_subresource(anchor_resource)))
            if not pending:
                return None

    return walk(root, resolver)


_SHARED_MAX: Final = 256
# A schema larger than this is not kept (and not hashed): its decision is made again by each run that meets it.
_SHARED_MAX_CHARS: Final = 1 << 20
_shared: OrderedDict[str, tuple[Validator | None, str | None]] = OrderedDict()
_shared_lock = threading.Lock()


def _schema_key(schema: Mapping[str, JsonValue]) -> str | None:
    """A hash of ``schema`` that is the same for the same schema whatever its key order, or ``None`` when it cannot or
    should not be kept."""
    try:
        text = canonical_json(schema)
    except (CanonicalJsonError, RecursionError, TypeError, ValueError):
        return None
    if len(text) > _SHARED_MAX_CHARS:
        return None
    return hashlib.sha256(text).hexdigest()


def _shared_get(key: str | None) -> tuple[Validator | None, str | None] | None:
    if key is None:
        return None
    with _shared_lock:
        found = _shared.get(key)
        if found is not None:
            _shared.move_to_end(key)
        return found


def _shared_put(key: str | None, validator: Validator | None, why: str | None) -> None:
    if key is None:
        return
    with _shared_lock:
        _shared[key] = (validator, why)
        _shared.move_to_end(key)
        while len(_shared) > _SHARED_MAX:
            _shared.popitem(last=False)


class ArgumentCheck:
    """Validators compiled once per tool schema; ``check`` answers ``()`` for valid arguments.

    A schema the validator cannot read at all (``SchemaError``) is not a reason to refuse the call: the tool's own
    checks still run behind the gateway. A schema whose references cannot be used (one that does not resolve, points
    at something that is not a schema, loops, or has a dynamic reference whose target depends on the path), or whose
    patterns no engine can read faithfully (too large for the Rust engine, not a regular expression, or more large
    patterns than the cache can hold) is different: it is decided here, once, and every call to that tool is refused
    with the same error, so no call can choose to reach the broken branch and skip the rest of the check. The same
    holds if the check itself fails, even on a schema nested too deeply to read (more than ``_MAX_SCHEMA_DEPTH``
    levels, counted, not left to the stack): the schema is refused, logged once, and the verdict is cached like any
    other. What only a call can show (a reference that points at something a path reaches, or a schema that loops
    where the arguments are shallow) is refused for that call, and for every later call to the tool, so the outcome
    never depends on which call came first. Arguments nested more than ``_MAX_SHALLOW_ARGUMENTS`` levels are refused
    alone: a caller can send them to any tool and must not mark one broken. The first call to a tool resolves every
    reference once (against a registry crawled once), so a schema with thousands of anchors pays for it then.

    What is decided about a schema is kept for the whole process, by a hash of the schema (``_shared``), not for this
    object alone: a new ``ArgumentCheck`` is made for every run, and would otherwise read every tool's schema again.
    """

    def __init__(self) -> None:
        # name -> (schema, validator, refusal, key of the schema in ``_shared``)
        self._compiled: dict[
            str, tuple[Mapping[str, JsonValue], Validator | None, SchemaRefusal | None, str | None]
        ] = {}

    def _validator(self, name: str, schema: Mapping[str, JsonValue]) -> Validator | None:
        with using(name):
            return self._entry(name, schema)[0]

    def _entry(
        self, name: str, schema: Mapping[str, JsonValue]
    ) -> tuple[Validator | None, SchemaRefusal | None]:
        cached = self._compiled.get(name)
        if cached is not None and (cached[0] is schema or cached[0] == schema):
            return cached[1], cached[2]
        key = _schema_key(schema)
        shared = _shared_get(key)
        decided = True
        if shared is not None:
            validator, why = shared
        else:
            try:
                validator, why = self._compile(schema)
            except RecursionError:
                # What the stack allows is the caller's, not the schema's: this object remembers it, the process does not.
                validator, why, decided = None, "it is nested too deeply to be read", False
            except Exception:
                validator, why, decided = None, "it could not be analysed", False
            if decided:
                _shared_put(key, validator, why)
        refusal = None
        if why is not None:
            refusal = _unreadable(why)
            _report_once("gateway.schema_unreadable", name, why)
        self._compiled[name] = (schema, validator, refusal, key)
        return validator, refusal

    @staticmethod
    def _compile(schema: Mapping[str, JsonValue]) -> tuple[Validator | None, str | None]:
        """The validator for ``schema`` and, if the schema cannot be used, why not."""
        document = dict(schema)
        if _depth(document, _MAX_SCHEMA_DEPTH) > _MAX_SCHEMA_DEPTH:
            return None, "it is nested too deeply to be read"
        # `pattern` and `patternProperties` are matched with the engine pydantic uses (rust_patterns).
        cls = with_rust_patterns(validator_for(document, default=Draft202012Validator))
        try:
            # Not the `regex` format: a pattern Rust reads and Python's `re` does not (`^a$*`) is still a pattern.
            cls.check_schema(document, format_checker=_SCHEMA_FORMATS)
        except SchemaError:
            return None, None
        # One registry, crawled once, shared by the walk and the validator: every lookup of an anchor would
        # otherwise crawl the whole document again. It has no way to fetch anything, so a remote `$ref` (an
        # outbound request on a sender's say-so, on the event loop) is just a `$ref` that does not resolve.
        root = Resource.from_contents(document, default_specification=DRAFT202012)
        base = root.id() or ""
        registry = SPECIFICATIONS.with_resource(base, root)
        # The library cannot crawl every schema (a draft-07 `dependencies` list); lookups then crawl for themselves,
        # as they always did, and the walk below says what it finds.
        with contextlib.suppress(Exception):
            registry = registry.crawl()
        resolver = registry.resolver(base_uri=base)
        candidate = cls(document, format_checker=FormatChecker(), _resolver=resolver)
        if (why := _unreadable_reference(root, resolver, PatternBudget())) is not None:
            return None, why
        return candidate, None

    def _refuse(self, name: str, schema: Mapping[str, JsonValue], why: str, *, for_good: bool) -> SchemaRefusal:
        """Remember that a call showed the schema cannot be read: every later call is refused too. ``for_good`` says
        whether the schema alone caused it (then every run is told), or the stack it was met on (then this one is)."""
        refusal = _unreadable(why)
        _report_once("gateway.schema_unreadable", name, why)
        key = self._compiled[name][3] if name in self._compiled else _schema_key(schema)
        self._compiled[name] = (schema, None, refusal, key)
        if for_good:
            _shared_put(key, None, why)
        return refusal

    def readable(self, name: str, schema: Mapping[str, JsonValue]) -> bool:
        return self._validator(name, schema) is not None

    def check(
        self, name: str, schema: Mapping[str, JsonValue], arguments: Mapping[str, JsonValue]
    ) -> tuple[FieldError, ...]:
        found: list[FieldError] = []
        try:
            # One check from reading the schema to the last field: a pattern read in both is one use of it.
            with using(name):
                validator, refusal = self._entry(name, schema)
                if refusal is not None:
                    return (refusal,)
                if validator is None:
                    return ()
                for error in validator.iter_errors(cast("dict[str, Any]", _lenient(schema, dict(arguments)))):
                    found.extend(e for e in _field_errors(error) if e not in found)
        except Unresolvable as error:
            why = f"a reference in it cannot be resolved on this path ({_shown_reference(error.ref)})"
            return (self._refuse(name, schema, why, for_good=True),)
        except PatternUnreadable as error:
            return (self._refuse(name, schema, error.reason, for_good=True),)
        except RecursionError:
            if _data_depth(arguments, _MAX_SHALLOW_ARGUMENTS) <= _MAX_SHALLOW_ARGUMENTS:
                # Shallow arguments cannot use up the stack: the schema loops or is too deep for this path.
                return (self._refuse(name, schema, "it loops or nests too deeply on this path", for_good=False),)
            # Deeply nested arguments: this call cannot be checked, so it is refused. The tool is not marked
            # broken, because a caller can send nested arguments to any tool.
            return (FieldError("", "is nested too deeply to be checked", "send a flatter structure"),)
        except (AttributeError, TypeError):
            _report_once("gateway.arguments_check_failed", name, "internal error")
            return (FieldError("", "could not be checked", "send the arguments again; if this repeats, tell an administrator"),)
        return tuple(sorted(found, key=lambda e: e.field)[:MAX_FIELD_ERRORS])


def schema_refusal_text(tool: str, refusal: FieldError) -> str:
    """What a model is told when the tool's own definition is broken: retrying cannot help."""
    return (
        f"{tool} cannot be called: its argument schema is broken ({refusal.problem}). Nothing was run. "
        "This is a fault in the tool's definition, not in your arguments; do not retry this tool, "
        "use another one or tell the user it is unavailable."
    )


def invalid_arguments_text(tool: str, errors: Iterable[FieldError]) -> str:
    lines = [f"The arguments for {tool} are not valid; nothing was run."]
    for error in errors:
        where = f"`{error.field}`" if error.field else "the arguments"
        lines.append(f"- {where} {error.problem}. Fix: {error.fix}.")
    lines.append("Correct the arguments and call the tool again.")
    return "\n".join(lines)


__all__ = [
    "MAX_FIELD_ERRORS",
    "ArgumentCheck",
    "FieldError",
    "SchemaRefusal",
    "invalid_arguments_text",
    "schema_refusal_text",
]
