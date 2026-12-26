"""One tool list per chat session (R4): what the native loop shows a model is fixed when the session starts.

The first request of a session journals the tools array it sent (``SESSION_TOOLS_SLOT``, the array in the content
store, one entry per list key: a chat that changes mode gets a list per mode). Every later request of the session,
in this run or a later one, after a compaction, a resume or a re-drive on another worker, sends that array byte for
byte: the provider's prompt cache keeps the tools prefix, and nothing can swap a tool in mid-session. A tool found
later is called through ``call_tool``.

A pinned tool the run no longer has (its MCP server removed it, an admin took it away) or whose input schema changed
fails closed with a plain message; a new chat picks the change up. A changed description alone is not refused: the
chat keeps showing the description it started with, and the arguments still match. That holds for the text inside the
input schema too (a parameter's description, title, examples, comments). A change of meaning must change the contract
(a new parameter, enum or type), not only its text.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final
from urllib.parse import unquote

from harness_core.contracts import canonical_digest
from harness_core.kernel.core.tool_schema import ToolSchema

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from harness_core.contracts.generated.enums import ToolErrorCode

SESSION_TOOLS_SLOT: Final = "session.toolLists"
# The keys of an engine's gateway lists in the same slot (``harness_core.engines.durable.tool_pin``): the loop's
# own lists are the others.
ENGINE_LIST_PREFIX: Final = "engine:"


def _entries(tools: Sequence[ToolSchema]) -> list[dict[str, object]]:
    return [{"name": t.name, "description": t.description, "inputSchema": t.input_schema} for t in tools]


def encode_tools(tools: Sequence[ToolSchema]) -> bytes:
    """The array as stored: every field, in the order sent."""
    return json.dumps(_entries(tools), ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def decode_tools(data: bytes) -> tuple[ToolSchema, ...]:
    raw = json.loads(data.decode("utf-8"))
    return tuple(
        ToolSchema(name=str(t["name"]), description=str(t["description"]), input_schema=dict(t["inputSchema"]))
        for t in raw
    )


def tools_digest(tools: Sequence[ToolSchema]) -> str:
    return canonical_digest(_entries(tools))


# The text a model reads in a schema; every other keyword is the contract.
_PROSE: Final = frozenset({"description", "title", "examples", "$comment"})
# Where a value is a subschema (or names subschemas), by keyword. Any other value (enum, const, default, required, an
# unknown keyword) is kept as it is and not walked: a ``description`` key there is data, not prose.
_SCHEMA_MAPS: Final = frozenset({"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"})
_SCHEMA_LISTS: Final = frozenset({"anyOf", "oneOf", "allOf", "prefixItems"})
_SCHEMA_ONE: Final = frozenset({
    "items", "additionalProperties", "additionalItems", "unevaluatedProperties", "unevaluatedItems",
    "not", "if", "then", "else", "contains", "propertyNames",
})


def _contract(schema: object) -> object:
    """``schema`` without its prose, walked by position: a property named ``description`` is kept."""
    if not isinstance(schema, dict):
        return schema
    out: dict[str, object] = {}
    for key, value in schema.items():
        if key in _PROSE:
            continue
        if key in _SCHEMA_MAPS and isinstance(value, dict):
            out[key] = {name: _contract(sub) for name, sub in value.items()}
        elif (key in _SCHEMA_LISTS or key == "items") and isinstance(value, list):  # a list ``items``: a tuple
            out[key] = [_contract(sub) for sub in value]
        elif key in _SCHEMA_ONE:
            out[key] = _contract(value)
        elif key == "dependencies" and isinstance(value, dict):  # draft-07: a subschema, or a list of property names
            out[key] = {name: _contract(sub) for name, sub in value.items()}
        else:
            out[key] = value
    return out


def _schema_refs(schema: object) -> Iterator[str]:
    """The ``$ref`` values at schema positions, walked as ``_contract`` walks: a ``$ref`` key in data (``const``, ``enum``,
    ``default``, ``examples``) is a value, not a reference."""
    if not isinstance(schema, dict):
        return
    for key, value in schema.items():
        if key in ("$ref", "$dynamicRef") and isinstance(value, str):
            yield value
        elif (key in _SCHEMA_MAPS or key == "dependencies") and isinstance(value, dict):
            for sub in value.values():
                yield from _schema_refs(sub)
        elif (key in _SCHEMA_LISTS or key == "items") and isinstance(value, list):
            for sub in value:
                yield from _schema_refs(sub)
        elif key in _SCHEMA_ONE:
            yield from _schema_refs(value)


def _reads_prose(ref: str) -> bool:
    """Whether a local JSON pointer passes through a prose keyword ``_contract`` strips, read by schema position: in
    ``#/properties/description`` the ``description`` is a property's name."""
    pointer = unquote(ref.partition("#")[2])
    if not pointer.startswith("/"):
        return False
    segs = [s.replace("~1", "/").replace("~0", "~") for s in pointer.split("/")[1:]]
    i = 0
    while i < len(segs):
        key = segs[i]
        if key in _PROSE:
            return True
        if key in _SCHEMA_MAPS or key in _SCHEMA_LISTS or key == "dependencies":
            i += 2  # the keyword, then a name or an index
        elif key == "items":
            i += 2 if i + 1 < len(segs) and segs[i + 1].isdigit() else 1  # a tuple's index, or the one subschema
        elif key in _SCHEMA_ONE:
            i += 1
        else:
            return False  # data or an unknown keyword: ``_contract`` keeps it whole
    return False


def _refs_prose(schema: object) -> bool:
    """A ``$ref`` that points through a prose keyword makes that text part of the contract."""
    return any(_reads_prose(ref) for ref in _schema_refs(schema))


def changed_since_pinned(
    name: str,
    pinned: Mapping[str, ToolSchema],
    current: ToolSchema | None,
    *,
    available: bool,
    withheld: str | None = None,
) -> tuple[str, ToolErrorCode] | None:
    """Why a call to ``name`` cannot run as the chat's list shows it, and the error code; ``None`` when it can.
    ``available``: the run has the tool. ``withheld``: why the run is never given it, which is then the answer: the
    tool was not removed (QAFINAL-FU-PW113)."""
    shown = pinned.get(name)
    if shown is None:
        return None
    if not available and withheld is not None:
        return withheld, "not_found"
    if not available:
        return (
            f"{name} is no longer available: it was removed after this chat started. "
            "Start a new chat to use the tools available now.",
            "not_found",
        )
    # The contract only (``_contract``): kept private, the MCP admission pin holds a tool on any text change. A schema
    # whose ``$ref`` reads prose is compared whole, since stripping that prose would hide a change of what it validates.
    if current is not None:
        whole = _refs_prose(current.input_schema) or _refs_prose(shown.input_schema)
        contract = (lambda s: s) if whole else _contract
    if current is not None and canonical_digest(contract(current.input_schema)) != canonical_digest(
        contract(shown.input_schema)
    ):
        return (
            f"{name} changed after this chat started, so this chat cannot call it as listed. "
            "Start a new chat to use its new version.",
            "invalid_call",
        )
    return None


__all__ = [
    "ENGINE_LIST_PREFIX",
    "SESSION_TOOLS_SLOT",
    "changed_since_pinned",
    "decode_tools",
    "encode_tools",
    "tools_digest",
]
