"""Cypher text with its names filled in.

Cypher takes no parameter for a label, so a label or a clause that differs between statements is put into a fixed
text here. A label comes through ``known_label``, a clause is text the code holds, and a value is always a query
parameter.
"""
from __future__ import annotations

import re

from app.config.constants.arangodb import CollectionNames
from app.config.constants.neo4j import collection_to_label

_LABELS = frozenset(collection_to_label(c.value) for c in CollectionNames)
_HOLE = re.compile(r"<<(\w+)>>")


def known_label(label: str) -> str:
    """``label``, when it is the label of one of our collections."""
    if label not in _LABELS:
        raise ValueError(f"not a label of ours: {label!r}")
    return label


def fill(template: str, **parts: str) -> str:
    """``template`` with each ``<<name>>`` replaced by ``parts[name]``. A part is not read for holes again."""
    if set(_HOLE.findall(template)) != set(parts):
        raise ValueError(f"the holes of the statement and the parts differ: {sorted(parts)}")
    return _HOLE.sub(lambda m: parts[m[1]], template)
