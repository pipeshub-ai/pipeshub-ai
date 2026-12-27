"""Node's text log lines as records (``backend/nodejs/apps/src/libs/services/logger.service.ts``), for the lanes.

A line is ``<time> - <logger> - <level> - [req:<id> thr:<n>] [<file>:<line>] - <message>[ | k=v ...]``, and may be
followed by a ``metadata: {`` block. The logger moves a known field (``org_id``, ``reason``, ...) of the right type out
of ``metadata`` into the ``| k=v`` suffix, a value quoted as JSON when it is not a bare token: a record is the message,
the suffix's fields and the metadata, the metadata winning where both carry a key.
"""

from __future__ import annotations

import contextlib
import json
import re
from typing import Any

_MESSAGE = re.compile(r"\[[^\]\s]+:\d+\] - (.*)$")
_FIELD = re.compile(r'(\w+)=("(?:[^"\\]|\\.)*"|\S+)')


def message_of(line: str) -> str:
    """The line's message without its ``| k=v`` suffix."""
    found = _MESSAGE.search(line)
    text = found.group(1) if found else line.rsplit(" - ", 1)[-1]
    return text.partition(" | ")[0]


def fields_of(line: str) -> dict[str, Any]:
    found = _MESSAGE.search(line)
    text = found.group(1) if found else line.rsplit(" - ", 1)[-1]
    out: dict[str, Any] = {}
    for key, raw in _FIELD.findall(text.partition(" | ")[2]):
        value: Any = raw
        if raw.startswith('"'):
            with contextlib.suppress(ValueError):
                value = json.loads(raw)
        out[key] = value
    return out


def record_at(lines: list[str], index: int) -> dict[str, Any]:
    """The record of ``lines[index]``: its message, its fields and the metadata block after it, if any."""
    line = lines[index]
    record: dict[str, Any] = {"message": message_of(line), **fields_of(line)}
    if index + 1 < len(lines) and lines[index + 1].startswith("metadata: {"):
        block = ["{"]
        for follow in lines[index + 2:]:
            block.append(follow)
            if follow == "}":
                break
        with contextlib.suppress(ValueError):
            record.update(json.loads("\n".join(block)))
    return record
