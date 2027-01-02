"""The push decoder: a request body to the changes of ``model.py``.

A request fails as a whole only when it cannot be read as sent; anything wrong inside one
entry refuses that entry alone. ``contract.py`` holds the shapes. Whether groups and org
grants are supported, and everything that needs stored state, is decided by ``rules.py``.
"""

import asyncio
import json
import math
import re
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import islice
from typing import get_args, get_origin

from pydantic import BaseModel, TypeAdapter, ValidationError

from app.connectors.sources.custom_source import contract
from app.connectors.sources.custom_source.model import (
    UNSET,
    Access,
    AccessChange,
    Body,
    Change,
    Content,
    DeleteTarget,
    Grant,
    lower_address,
    version_allowed,
)

#: Routes under ``/ingest`` that only take access away or delete have the smaller body limit.
_URGENT = ("/access/changes", "/items/access", "/delete")
_ENTITY = {"/containers": "container", "/groups": "group"}
_PER_ENTRY_ENTITY = ("/access/changes", "/delete")
_MAX_MESSAGE, _MAX_ERRORS = 300, 10
# Far above any entry the models take, counted as ``_far_too_large`` does: text or blocks
# (at most 3 a byte of their JSON), 10,000 grants, and attributes, people and links.
_MAX_ENTRY_SIZE = (
    3 * contract.LIMITS["inlineBytes"]
    + 320 * contract.LIMITS["grantsPerRequest"]
    + 4 * (contract.LIMITS["attributeBytes"] + contract.LIMITS["factsBytes"])
)

_NOT_AN_ATTRIBUTE_VALUE = (
    "Is not a value an attribute takes: a text, a number, true or false, or at most "
    f"{contract.MAX_VALUES_PER_ATTRIBUTE} texts."
)
_UNSTORABLE = re.compile(r"[\x00\ud800-\udfff]")
_NOT_IN_A_VALUE = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")
_ID = TypeAdapter(contract.Id)
_QUOTED = re.compile(rb'"[^"]*+"?')
_DIGITS_AS_ZERO = bytes.maketrans(b"123456789", b"000000000")
# Python refuses to read a whole number of more digits than this.
_MAX_DIGITS = 4300
_NOT_QUOTE_OR_OPENING = bytes(set(range(256)) - set(b'"[{'))
# Pydantic puts the chosen member of a union into the location; it is not a field.
_GRANT_LISTS = ("grants", "add", "remove")
_BLOCK_LISTS = ("blocks", "block_groups")
_BLOCK_TYPES = ("text", "image", "table_row", "text_section", "list", "ordered_list", "table")

DECODE_SECONDS = 5.0
"""No entry but the first is looked at after this long: a body made to be slow does not keep its turn from others."""

Entry = Change | AccessChange | DeleteTarget | contract.UploadEntry


@dataclass(frozen=True)
class Refused:
    """One entry that is not saved. ``contract.ENTRY_CODES`` says whether to send it again."""

    index: int
    entity: str | None
    external_id: str | None
    code: str
    field_errors: tuple[dict[str, str], ...] = ()
    #: An id sent as a text that cannot be stored, made fit to show.
    bad_id: str | None = None


@dataclass(frozen=True)
class RequestError:
    """The whole request is refused and nothing is done."""

    code: str
    message: str
    details: dict = field(default_factory=dict)
    field_errors: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True)
class Decoded:
    #: Each with its place in the request, which the answer is given by.
    changes: tuple[tuple[int, Entry], ...] = ()
    refused: tuple[Refused, ...] = ()
    request_error: RequestError | None = None
    #: The full sync the request names.
    session: str | None = None


async def decode_push(body: bytes, route: str, *, now_ms: int) -> Decoded:
    """``route`` is a key of ``contract.BATCHES``.

    Off the event loop: a body of 8 MB, or a text that makes the image check parse it,
    takes seconds of CPU.
    """
    return await asyncio.to_thread(_decode, body, route, now_ms)


class _NotStrictJson(ValueError):
    pass


@dataclass(frozen=True)
class _Unread:
    """Stands where a value could not be taken as sent, so that only the entry holding it is refused."""

    why: str


class _Repeated(dict):
    """An object that had ``key`` more than once."""

    key: str


def _not_a_number(text: str) -> float:
    raise _NotStrictJson("NaN and Infinity are not accepted.")


def _printable(text: str) -> str:
    """Fit to send back: the sender's own names may hold halves of characters."""
    return text[:_MAX_MESSAGE].encode("utf-8", "replace").decode("utf-8")


def _field_error(path: str, message: str) -> dict[str, str]:
    return {"field": _printable(path), "message": _printable(message)}


def _fail(message: str, **rest: object) -> Decoded:
    return Decoded(request_error=RequestError("invalid_request", message, **rest))


def _too_deep(value: object, levels: int) -> bool:
    """Level by level: no recursion, and nothing kept but references."""
    level = [value] if isinstance(value, (dict, list)) else []
    for _ in range(levels):
        level = [
            below
            for node in level
            for below in (node.values() if isinstance(node, dict) else node)
            if isinstance(below, (dict, list))
        ]
    return bool(level)


def _walk(value: object) -> Iterator[tuple[tuple, object]]:
    """Every key and value of ``value`` with its path. A path is built only for what is yielded and matched."""
    stack: list[tuple[tuple | None, object]] = [(None, value)]
    while stack:
        link, node = stack.pop()
        pairs = node.items() if isinstance(node, dict) else enumerate(node)
        for key, below in pairs:
            here = (link, key)
            if isinstance(node, dict):
                yield here, key
            if isinstance(below, (dict, list)):
                if below:
                    stack.append((here, below))
            else:
                yield here, below


def _parts(link: tuple | None) -> tuple:
    out = []
    while link is not None:
        link, key = link
        out.append(key)
    return tuple(reversed(out))


def _containers(body: bytes) -> int:
    """The arrays and objects the body opens, without parsing it: ``[`` and ``{`` outside strings.

    Built from steps that each read the body once, so no body can make it slow. A body that
    is not JSON is counted as far as the parser would get with it.
    """
    # Pairs of backslashes go first, so that what is left before a quote escapes it.
    marks = body.replace(rb"\\", b"").replace(rb'\"', b"").translate(None, _NOT_QUOTE_OR_OPENING)
    # Two quotes side by side hold no bracket, and dropping them leaves the other pairs as they were.
    return len(_QUOTED.sub(b"", marks.replace(b'""', b"")))


def _parse(body: bytes) -> tuple[object, bool]:
    """The value, and whether something in it is marked as not readable."""
    marked = False

    def unrepeated(pairs: list[tuple[str, object]]) -> dict[str, object]:
        nonlocal marked
        out = dict(pairs)
        if len(out) == len(pairs):
            return out
        marked = True
        repeated = _Repeated(out)
        repeated.key = Counter(key for key, _ in pairs).most_common(1)[0][0]
        return repeated

    def finite(text: str) -> float | _Unread:
        nonlocal marked
        number = float(text)
        if math.isfinite(number):
            return number
        marked = True
        return _Unread("Is too large a number.")

    def whole(text: str) -> int | _Unread:
        nonlocal marked
        try:
            return int(text)
        except ValueError:
            marked = True
            return _Unread("Is too long a number.")

    # A hook for whole numbers costs a call for each, so only a body with a run of digits that long has one.
    long_number = b"0" * (_MAX_DIGITS + 1) in body.translate(_DIGITS_AS_ZERO)
    # Decoded first: json.loads of bytes would also take UTF-16 and UTF-32.
    value = json.loads(
        body.decode("utf-8"), object_pairs_hook=unrepeated, parse_constant=_not_a_number, parse_float=finite,
        parse_int=whole if long_number else None,
    )
    return value, marked


def _unread_in(entry: object) -> tuple[str, str] | None:
    """Where the first marked value of the entry is, and what is wrong with it."""
    stack: list[tuple[tuple | None, object]] = [(None, entry)]
    while stack:
        link, node = stack.pop()
        if isinstance(node, _Unread):
            return _path(_parts(link)), node.why
        if isinstance(node, _Repeated):
            return _path((*_parts(link), node.key)), "The key is repeated."
        if isinstance(node, (dict, list)):
            pairs = node.items() if isinstance(node, dict) else enumerate(node)
            stack.extend(((link, key), below) for key, below in pairs)
    return None


def _invalid(message: str, **rest: object) -> RequestError:
    return RequestError("invalid_request", message, **rest)


def _read(body: bytes, limit: str) -> tuple[dict, bool] | RequestError:
    """The request's object and whether something in it is marked as not readable, or why there is none."""
    if len(body) > contract.LIMITS[limit]:
        return RequestError(
            "body_too_large", "The request body is too large.", {"limit": limit, "max": contract.LIMITS[limit]},
        )
    most = contract.LIMITS["jsonContainers"]
    # Parsed, millions of empty arrays take over a gigabyte.
    if _containers(body) > most:
        return RequestError(
            "body_too_large", "The request holds too many arrays and objects.",
            {"limit": "jsonContainers", "max": most},
        )
    try:
        request, marked = _parse(body)
    except _NotStrictJson as e:
        return _invalid(str(e))
    except RecursionError:
        return _invalid(f"Nested more than {contract.LIMITS['jsonLevels']} levels deep.")
    except ValueError:
        return _invalid("The body is not valid JSON.")
    if not isinstance(request, dict):
        return _invalid("The body must be a JSON object.")
    if isinstance(request, _Repeated):
        return _invalid("A key is repeated.", field_errors=(_field_error(request.key, "The key is repeated."),))
    return request, marked


def read_json(body: bytes) -> dict | RequestError:
    """A request that is not a batch of entries, read as strictly as one: anything wrong refuses all of it."""
    read = _read(body, "requestBytes")
    if isinstance(read, RequestError):
        return read
    request, marked = read
    if marked:
        path, why = _unread_in(request)
        return _invalid("The request cannot be read as sent.", field_errors=(_field_error(path, why),))
    levels = contract.LIMITS["jsonLevels"]
    if _too_deep(request, levels):
        return _invalid(f"Nested more than {levels} levels deep.")
    return request


@dataclass(frozen=True)
class Invalid:
    """A request its model does not take, in what a route answers with. Worked out in the thread: the errors of a
    ``ValidationError`` are built all at once, so no route is handed one."""

    first: dict
    fields: tuple[dict[str, str], ...]


async def decode_request(body: bytes, model: type[BaseModel]) -> BaseModel | RequestError | Invalid:
    """A request that is not a batch of entries, as its model, or why it is not one. Off the event loop, like
    ``decode_push``: a body full of wrong things takes seconds to refuse."""
    return await asyncio.to_thread(_decode_request, body, model)


def _decode_request(body: bytes, model: type[BaseModel]) -> BaseModel | RequestError | Invalid:
    read = read_json(body)
    if isinstance(read, RequestError):
        return read
    # Before the model, which makes one error object for each of them.
    if (crowded := _too_many_names(read)) is not None:
        return _invalid("The request cannot be read as sent.", field_errors=(_field_error(*crowded),))
    names = _unknown_names(read, model, "")
    if first := list(islice(names, _MAX_ERRORS)):
        return _unknown(first, sum(1 for _ in names))
    try:
        return model.model_validate(read)
    except ValidationError as e:
        return Invalid(e.errors(include_url=False, include_input=False)[0], field_errors(e)[1])


def _unknown(names: list[str], more: int = 0) -> RequestError:
    """At most ``_MAX_ERRORS`` of the names, and how many there are beyond them."""
    more += max(len(names) - _MAX_ERRORS, 0)
    message = "The request has a field that is not known."
    return _invalid(
        f"{message} {more} more are not listed." if more else message,
        field_errors=tuple(_field_error(name, "Is not a known field.") for name in names[:_MAX_ERRORS]),
    )


def _unknown_names(value: object, model: type[BaseModel], at: str) -> Iterator[str]:
    """The names no model has, in the object and in the lists of objects it holds."""
    if not isinstance(value, dict):
        return
    for name, below in value.items():
        known = model.model_fields.get(name)
        if known is None:
            yield at + name
        elif isinstance(below, list) and get_origin(known.annotation) is list:
            item = get_args(known.annotation)[0]
            if isinstance(item, type) and issubclass(item, BaseModel):
                for index, one in enumerate(below):
                    yield from _unknown_names(one, item, f"{at}{name}.{index}.")


def _decode(body: bytes, route: str, now_ms: int) -> Decoded:
    stop = time.monotonic() + DECODE_SECONDS
    envelope, listed, model = contract.BATCHES[route]
    read = _read(body, "urgentRequestBytes" if route in _URGENT else "requestBytes")
    if isinstance(read, RequestError):
        return Decoded(request_error=read)
    request, marked = read

    entries = request.get(listed)
    if isinstance(entries, list) and len(entries) > contract.LIMITS["itemsPerRequest"]:
        most = contract.LIMITS["itemsPerRequest"]
        return _fail(f"A request holds at most {most} entries.", details={"limit": "itemsPerRequest", "max": most})
    # Named here: pydantic cannot put a name with half a character into a location.
    if unknown := [name for name in request if name not in envelope.model_fields]:
        return Decoded(request_error=_unknown(unknown))
    try:
        session = getattr(envelope.model_validate(request), "session", None)
    except ValidationError as e:
        return _fail("The request is not as described.", field_errors=field_errors(e)[1])
    most = contract.LIMITS["grantsPerRequest"]
    if sum(map(_grants_in, entries)) > most:
        return _fail(f"A request holds at most {most} grants.", details={"limit": "grantsPerRequest", "max": most})

    keys = [_key(route, entry) for entry in entries]
    seen = Counter(key for key in keys if key is not None)
    changes: list[tuple[int, Entry]] = []
    refused: list[Refused] = []
    for turn, index in enumerate(_parents_first(entries, keys)):
        key = keys[index]
        # Taken out of the request, so that what was parsed of it is freed when it is done.
        entry, entries[index] = entries[index], None
        if turn and time.monotonic() > stop:
            result = "not_processed", ()
        elif key is not None and seen[key] > 1:
            result = "duplicate_id", (_field_error("id", "The same id is in this request twice."),)
        else:
            result = _entry(route, model, entry, now_ms, marked=marked)
        if isinstance(result, tuple):
            refused.append(Refused(index, _entity(route, entry), _known_id(entry), *result, _bad_id(entry)))
        else:
            changes.append((index, result))
    return Decoded(
        tuple(sorted(changes, key=lambda one: one[0])), tuple(sorted(refused, key=lambda one: one.index)),
        session=session,
    )


def _parents_first(entries: list, keys: list) -> list[int]:
    """The places of the entries, each after the one in the same request that it names as ``parent``. When the time
    ends, what was looked at then stands on its own, and whatever order a request is sent in, sending it again
    gets further."""
    place = {key: index for index, key in enumerate(keys) if key is not None}
    order: list[int] = []
    taken: set[int] = set()
    for start in range(len(keys)):
        chain, index = [], start
        while index is not None and index not in taken:
            taken.add(index)
            chain.append(index)
            entry, key = entries[index], keys[index]
            parent = entry.get("parent") if key is not None else None
            index = place.get((key[0], parent)) if isinstance(parent, str) else None
        order.extend(reversed(chain))
    return order


def _grants_in(entry: object) -> int:
    if not isinstance(entry, dict):
        return 0
    access = entry.get("access")
    lists = [access.get("grants") if isinstance(access, dict) else None]
    lists += [entry.get(name) for name in ("members", "add", "remove")]
    return sum(len(one) for one in lists if isinstance(one, list))


def _entity(route: str, entry: object) -> str | None:
    if route not in _PER_ENTRY_ENTITY:
        return _ENTITY.get(route, "item")
    named = entry.get("entity") if isinstance(entry, dict) else None
    return named if named in ("item", "container", "group") else None


def _key(route: str, entry: object) -> tuple[str | None, str] | None:
    ident = entry.get("id") if isinstance(entry, dict) else None
    return (_entity(route, entry), ident) if isinstance(ident, str) else None


def _known_id(entry: object) -> str | None:
    """The id to answer with: only one that could be stored."""
    try:
        return _ID.validate_python(entry["id"], strict=True)
    except (ValidationError, KeyError, TypeError):
        return None


def _bad_id(entry: object) -> str | None:
    sent = entry.get("id") if isinstance(entry, dict) and _known_id(entry) is None else None
    return ascii(sent[:200]) if isinstance(sent, str) else None


def _path(parts: tuple) -> str:
    out: list[str] = []
    for n, part in enumerate(parts):
        if n >= 2 and isinstance(parts[n - 1], int) and parts[n - 2] in _GRANT_LISTS \
                and part in ("user", "group", "org"):
            continue
        if n >= 2 and isinstance(parts[n - 1], int) and parts[n - 2] in _BLOCK_LISTS and part in _BLOCK_TYPES:
            continue
        out.append(str(part))
        if n >= 2 and parts[n - 2:n] == ("attributes", "values"):
            break
    return ".".join(out)


def field_errors(error: ValidationError) -> tuple[str, tuple[dict[str, str], ...]]:
    """The entry code and what is wrong where."""
    code = "invalid_entry"
    found: dict[str, str] = {}
    for one in error.errors(include_url=False, include_input=False):
        loc, kind, message = one["loc"], one["type"], one["msg"].removeprefix("Value error, ")
        if named := one.get("ctx", {}).get("field"):
            loc = (*loc, named)
        if kind == "text_too_large":
            code = kind
        elif kind == "too_long" and loc and loc[-1] in ("grants", "members"):
            code = "too_many_grants"
        elif kind in ("greater_than_equal", "less_than_equal") and loc and loc[-1] == "version":
            code = "version_out_of_range"
        if message.startswith("does not match"):
            message = "Has a character or a form that is not allowed."
        elif kind == "union_tag_invalid":
            loc = (*loc, "type")
            # Pydantic's words hold whatever was sent as the type.
            message = "Is not a known type."
        elif loc[:2] == ("attributes", "values") and len(loc) > 2 and loc[-1] != "[key]" and kind != "invalid_entry":
            message = _NOT_AN_ATTRIBUTE_VALUE
        found.setdefault(_path(loc), message)
    return code, tuple(_field_error(path, message) for path, message in list(found.items())[:_MAX_ERRORS])


def _far_too_large(value: object) -> bool:
    """8 for each value and 1 for each character of its strings and keys, up to the bound."""
    size, stack = 0, [value]
    while stack and size <= _MAX_ENTRY_SIZE:
        node = stack.pop()
        size += 8
        if isinstance(node, str):
            size += len(node)
        elif isinstance(node, dict):
            size += sum(map(len, node))
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return size > _MAX_ENTRY_SIZE


def _too_many_names(value: object) -> tuple[str, str] | None:
    """Where an object holds more names than any object of a request takes, and what to say. Looked at before any
    model: an object with names of its own makes one error object for each name the model does not have."""
    most = contract.LIMITS["namesPerObject"]
    stack: list[tuple[tuple | None, object]] = [(None, value)]
    while stack:
        link, node = stack.pop()
        if isinstance(node, dict):
            if len(node) > most:
                return _path(_parts(link)), f"At most {most} names in one object."
            pairs = node.items()
        else:
            pairs = enumerate(node)
        stack.extend(((link, key), below) for key, below in pairs if isinstance(below, (dict, list)))
    return None


def _over_a_count(entry: dict) -> tuple[str, str] | None:
    """The first list of the entry that holds more than the contract takes, counted before the model."""
    attributes, content = entry.get("attributes"), entry.get("content")
    values = attributes.get("values") if isinstance(attributes, dict) else None
    if isinstance(values, dict):
        for name, value in values.items():
            if isinstance(value, list) and len(value) > contract.MAX_VALUES_PER_ATTRIBUTE:
                return f"attributes.values.{name}", _NOT_AN_ATTRIBUTE_VALUE
    blocks = content.get("blocks") if isinstance(content, dict) else None
    if isinstance(blocks, dict):
        for name, most in (("blocks", contract.MAX_BLOCKS), ("block_groups", contract.MAX_GROUPS)):
            if isinstance(listed := blocks.get(name), list) and len(listed) > most:
                return f"content.blocks.{name}", f"At most {most} of them."
    return None


def _bad_characters(entry: dict) -> str | None:
    """Where a string cannot be stored. The models check titles and ids, not text, blocks or keys.

    Attribute values are short texts and take no control or direction characters either.
    """
    for link, node in _walk(entry):
        if link[1] == "__proto__":  # no canonical JSON form, so nothing that holds it has a digest
            return _path(_parts(link))
        if isinstance(node, str) and (_UNSTORABLE.search(node) or _NOT_IN_A_VALUE.search(node)):
            path = _parts(link)
            if path[:2] == ("attributes", "values") or _UNSTORABLE.search(node):
                return _path(path)
    return None


def _too_big_number(entry: dict) -> str | None:
    for link, node in _walk(entry):
        if type(node) is int and abs(node) > contract.MAX_SAFE_INTEGER:
            return _path(_parts(link))
    return None


def _whole_floats_as_int(entry: dict) -> None:
    """A typed client may hold a whole number as 42000.0. FLOAT attributes take an int as well."""
    attributes = entry.get("attributes")
    values = attributes.get("values") if isinstance(attributes, dict) else None
    if not isinstance(values, dict):
        return
    for name, value in values.items():
        if type(value) is float and value.is_integer() and abs(value) <= contract.MAX_SAFE_INTEGER:
            values[name] = int(value)


def _entry(
    route: str, model: type[BaseModel], entry: object, now_ms: int, *, marked: bool,
) -> Entry | tuple[str, tuple]:
    """The change, or the code and field errors that refuse the entry."""
    if marked and (unread := _unread_in(entry)) is not None:
        return "invalid_entry", (_field_error(*unread),)
    # The request and its list are two of the levels.
    levels = contract.LIMITS["jsonLevels"]
    if _too_deep(entry, levels - 2):
        return "invalid_entry", (_field_error("", f"Nested more than {levels} levels deep."),)
    if not isinstance(entry, dict):
        return "invalid_entry", (_field_error("", "An entry is an object."),)
    if (crowded := _too_many_names(entry)) is not None:
        return "invalid_entry", (_field_error(*crowded),)
    # Both before the entry is written out and read again, which costs several times its size.
    if unknown := [name for name in entry if name not in model.model_fields]:
        return "invalid_entry", tuple(_field_error(name, "Is not a known field.") for name in unknown[:_MAX_ERRORS])
    if _far_too_large(entry):
        code, path = ("text_too_large", "content") if _far_too_large(entry.get("content")) else ("invalid_entry", "")
        return code, (_field_error(path, "Is far larger than any entry can be."),)
    if (over := _over_a_count(entry)) is not None:
        return "invalid_entry", (_field_error(*over),)
    if (path := _bad_characters(entry)) is not None:
        return "invalid_entry", (_field_error(path, "Has a character that is not allowed."),)
    _whole_floats_as_int(entry)
    try:
        # As JSON: strict mode takes addresses and enumerations from JSON, not from Python strings.
        checked = model.model_validate_json(json.dumps(entry))
    except ValidationError as e:
        return field_errors(e)
    if (path := _too_big_number(entry)) is not None:
        code = "version_out_of_range" if path.endswith(("version", "Version")) and path != "attributes.schemaVersion" \
            else "invalid_entry"
        return code, (_field_error(path, "Is larger than 2^53 - 1."),)

    if entry.get("restoreOf") is not None:
        needed = {"/items": ("content", "access"), "/containers": ("access",)}.get(route, ())
        if missing := [name for name in needed if name not in entry]:
            return "restore_incomplete", tuple(_field_error(name, "A restore carries it.") for name in missing)

    access = getattr(checked, "access", None)
    for path, version in (("version", getattr(checked, "version", None)),
                          ("access.version", access.version if access else None)):
        if version is not None and not version_allowed(version, now_ms):
            return "version_out_of_range", (_field_error(path, "Is later than five minutes from now."),)

    if isinstance(checked, contract.UploadEntry):
        ending = checked.fileName.rpartition(".")
        if not ending[1] or ending[2].lower() not in contract.FILE_TYPES:
            refused = f"ending in .{ending[2].lower()}" if ending[1] else "without an ending"
            return "type_not_allowed", (_field_error("fileName", f"Files {refused} cannot be indexed."),)
        return checked
    return _CHANGES[type(checked)](checked)


# ---- contract models to model.py --------------------------------------------

def _named(entry: BaseModel, name: str, as_name: str | None = None) -> object:
    """The value of a field the sender named, ``None`` included; else unset."""
    return getattr(entry, as_name or name) if (as_name or name) in entry.model_fields_set else UNSET


def _grants(grants: list | None) -> tuple[Grant, ...]:
    return tuple(
        Grant("user", email=lower_address(g.email)) if g.type == "user"
        else Grant("group", id=g.id) if g.type == "group"
        else Grant("org")
        for g in grants or ()
    )


def _access(access: contract.Access | None) -> Access:
    if access is None:
        return UNSET
    return Access(access.version, access.inheritFrom, access.combine, _grants(access.grants))


def _sent(model: BaseModel) -> dict:
    return model.model_dump(mode="json", exclude_unset=True)


def _body(content: contract.Content) -> Body:
    if content.text is not None:
        return Body("text", content.mimeType or "text/plain", content.text)
    if content.blocks is not None:
        return Body("blocks", data=content.blocks.model_dump(mode="json", exclude_none=True, exclude_defaults=True))
    if content.contentRef is not None:
        # The writer finds the upload and puts its hash here.
        return Body("ref", ref=content.contentRef)
    return Body("none", reason=content.none)


def _item(entry: contract.ItemEntry) -> Change:
    given = entry.model_fields_set
    people = UNSET if entry.people is None else tuple(
        {**_sent(p), **({"email": lower_address(p.email)} if p.email is not None else {})} for p in entry.people
    )
    content = Content(
        title=entry.title,
        url=_named(entry, "url"),
        created_at=_named(entry, "created_at", "createdAt"),
        updated_at=_named(entry, "updated_at", "updatedAt"),
        body=_body(entry.content) if "content" in given else UNSET,
        attributes={"schema_version": entry.attributes.schemaVersion, "values": entry.attributes.values}
        if "attributes" in given else UNSET,
        type=_named(entry, "type"),
        people=people,
        links=UNSET if entry.links is None else tuple(_sent(link) for link in entry.links),
        fields=_sent(entry.fields) if "fields" in given else UNSET,
    )
    return Change(
        "item", entry.id, entry.kind, entry.version, content,
        container=_named(entry, "container"), parent=_named(entry, "parent"),
        access=_access(entry.access), restore_of=entry.restoreOf,
    )


def _container(entry: contract.ContainerEntry) -> Change:
    return Change(
        "container", entry.id, entry.kind, entry.version,
        Content(title=entry.name, url=_named(entry, "url")),
        parent=_named(entry, "parent"), access=_access(entry.access), restore_of=entry.restoreOf,
    )


def _group(entry: contract.GroupEntry) -> Change:
    members = tuple(Grant("user", email=lower_address(email)) for email in entry.members)
    return Change(
        "group", entry.id, version=entry.version, content=Content(title=entry.name),
        access=Access(entry.version, "none", None, members), restore_of=entry.restoreOf,
    )


_CHANGES = {
    contract.ItemEntry: _item,
    contract.ContainerEntry: _container,
    contract.GroupEntry: _group,
    contract.ItemAccessEntry: lambda e: Change("item", e.id, access=_access(e.access)),
    contract.AccessChangeEntry: lambda e: AccessChange(
        e.entity, e.id, e.version, e.baseVersion, _grants(e.add), _grants(e.remove),
    ),
    contract.DeleteEntry: lambda e: DeleteTarget(e.entity, e.id, e.version, cascade=e.cascade),
}
