"""A tool schema's ``pattern`` read as pydantic (Rust regex) and zod (JS ``RegExp``) read it (G-148).

Python's own ``$`` also matches before a trailing newline, so a value ending in a newline passed ``^/[^ ]+$`` at the
Tool Gateway and was then refused by the models that parse the same document. ``\\Z`` is Python's end of text. The
rewrite is made in the schema document, not in a validator class, so it also holds in a subschema that names its
own ``$schema`` (jsonschema then picks the stock draft class for it and would drop a class-level override).
"""

from __future__ import annotations

import re
from typing import Any, Final, cast
from urllib.parse import quote, unquote

# Instances, not schema: a field called ``pattern`` in an example or a default is data and stays as written.
SCHEMA_DATA_KEYWORDS: Final = frozenset({"examples", "default", "const", "enum"})
# Keywords whose value maps a name the author chose to a subschema: ``pattern`` there is a field, not a keyword.
SCHEMA_NAME_MAPS: Final = frozenset(
    {"properties", "$defs", "definitions", "dependentSchemas", "dependencies"}
)

# ``(?m)`` and ``(?im:...)`` make ``$`` line-scoped in every engine, so such a pattern is already portable.
_MULTILINE = re.compile(r"\(\?[a-zA-Z]*m[a-zA-Z]*(?:-[a-zA-Z]*)?[:)]")
_VERBOSE = re.compile(r"\(\?[a-zA-Z]*x[a-zA-Z]*(?:-[a-zA-Z]*)?[:)]")


def _class_end(pattern: str, start: int) -> int:
    """The index after the ``[...]`` class that opens at ``start`` (a ``]`` first in the class is a literal)."""
    i = start + 1
    if pattern[i : i + 1] == "^":
        i += 1
    if pattern[i : i + 1] == "]":
        i += 1
    while i < len(pattern) and pattern[i] != "]":
        i += 2 if pattern[i] == "\\" else 1
    return min(i + 1, len(pattern))


def portable_pattern(pattern: str) -> str:
    """``pattern`` with every anchoring ``$`` read as the end of the text.

    A ``$`` after an escape, inside a ``[...]`` class, in a ``(?#...)`` comment or in a verbose-mode ``#`` comment
    is not an anchor and stays as written. A pattern that sets the ``m`` flag is left alone.
    """
    if _MULTILINE.search(pattern):
        return pattern
    verbose = _VERBOSE.search(pattern) is not None
    out: list[str] = []
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == "\\":
            out.append(pattern[i : i + 2])
            i += 2
        elif char == "[":
            end = _class_end(pattern, i)
            out.append(pattern[i:end])
            i = end
        elif pattern.startswith("(?#", i):
            end = pattern.find(")", i)
            end = len(pattern) if end < 0 else end + 1
            out.append(pattern[i:end])
            i = end
        elif verbose and char == "#":
            end = pattern.find("\n", i)
            end = len(pattern) if end < 0 else end
            out.append(pattern[i:end])
            i = end
        elif char == "$":
            # ``\Z`` cannot take a quantifier in Python; a group can.
            repeated = pattern[i + 1 : i + 2] in {"*", "+", "?", "{"}
            out.append("(?:\\Z)" if repeated else "\\Z")
            i += 1
        else:
            out.append(char)
            i += 1
    return "".join(out)


class _Rewrite:
    def __init__(self) -> None:
        self.originals: dict[str, str] = {}
        self.authored: set[str] = set()

    def pattern(self, pattern: str) -> str:
        self.authored.add(pattern)
        portable = portable_pattern(pattern)
        if portable != pattern:
            self.originals[portable] = pattern
        return portable

    def pointer(self, ref: str) -> str:
        """A ``$ref`` whose pointer passes through a ``patternProperties`` key follows the key's new spelling."""
        head, hash_, fragment = ref.partition("#")
        if not hash_ or not fragment.startswith("/"):
            return ref
        parts = [
            unquote(p).replace("~1", "/").replace("~0", "~")
            for p in fragment[1:].split("/")
        ]
        out: list[str] = []
        i = 0
        while i < len(parts):
            out.append(parts[i])
            if parts[i] == "patternProperties" and i + 1 < len(parts):
                out.append(self.pattern(parts[i + 1]))
                i += 2
            elif parts[i] in SCHEMA_NAME_MAPS and i + 1 < len(parts):
                out.append(parts[i + 1])
                i += 2
            else:
                i += 1
        if out == parts:
            return ref
        encoded = (quote(p.replace("~", "~0").replace("/", "~1"), safe="") for p in out)
        return f"{head}#/{'/'.join(encoded)}"

    def schema(self, node: object) -> object:
        if isinstance(node, list):
            return [self.schema(item) for item in cast("list[object]", node)]
        if not isinstance(node, dict):
            return node
        out: dict[str, object] = {}
        for key, value in cast("dict[str, object]", node).items():
            if key in SCHEMA_DATA_KEYWORDS:
                out[key] = value
            elif key == "pattern" and isinstance(value, str):
                out[key] = self.pattern(value)
            elif key == "$ref" and isinstance(value, str):
                out[key] = self.pointer(value)
            elif key == "patternProperties" and isinstance(value, dict):
                merged: dict[str, object] = {}
                for name, sub in cast("dict[str, object]", value).items():
                    new = self.pattern(name)
                    rewritten = self.schema(sub)
                    # Two keys that differ only in ``$`` vs ``\Z`` are one key now; an instance must satisfy both.
                    merged[new] = (
                        {"allOf": [merged[new], rewritten]}
                        if new in merged
                        else rewritten
                    )
                out[key] = merged
            elif key in SCHEMA_NAME_MAPS and isinstance(value, dict):
                out[key] = {
                    name: self.schema(sub)
                    for name, sub in cast("dict[str, object]", value).items()
                }
            else:
                out[key] = self.schema(value)
        return out


def portable_schema(schema: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """``schema`` with its patterns made portable, and a map from each new spelling back to the author's.

    A spelling the author also wrote themselves is left out of the map, so a message never shows a pattern the
    author did not write.
    """
    rewrite = _Rewrite()
    document = cast("dict[str, Any]", rewrite.schema(schema))
    originals = {
        portable: original
        for portable, original in rewrite.originals.items()
        if portable not in rewrite.authored
    }
    return document, originals


def as_written(text: str, originals: dict[str, str]) -> str:
    """``text`` with each rewritten pattern shown as the author wrote it, in plain and in ``repr`` spelling."""
    for portable, original in sorted(originals.items(), key=lambda kv: -len(kv[0])):
        text = text.replace(portable, original)
        text = text.replace(
            portable.replace("\\", "\\\\"), original.replace("\\", "\\\\")
        )
    return text


__all__ = [
    "SCHEMA_DATA_KEYWORDS",
    "SCHEMA_NAME_MAPS",
    "as_written",
    "portable_pattern",
    "portable_schema",
]
