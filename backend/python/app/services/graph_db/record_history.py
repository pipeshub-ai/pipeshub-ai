"""Where each store keeps a record's history document (``app/modules/attributes/history.py``), and how it goes with its record.

- ArangoDB: collection ``recordHistory``, ``_key`` = the record's id.
- Neo4j: nodes labelled ``RecordHistory`` with a unique ``recordId``, no relationship. The document is one byte-array property,
  ``hBin`` (``neo4j_bytes``).
- PostgreSQL: table ``graph.record_history`` (graph_0044), whose foreign key to the record's row in ``graph.nodes`` deletes it
  with the record in the same statement.

Each stored document carries ``orgId``, ``connectorId``, ``hrev`` and ``bytes`` (the encoded document's length, which bounds a
read page before the documents are read).

A record deleted while a write runs is reported missing by that write (``history.apply_history_change``) on every store: never an
error, and never a failure of the other records of its batch.

A delete must not leave a document behind, and a write must not create one for a record a concurrent delete removes:

- PostgreSQL: the foreign key. An insert takes the record's row ``FOR KEY SHARE`` first, waits for a delete holding it, and skips
  the record once that delete commits.
- Neo4j: both sides take the record's lock first (``SET r.id = r.id``, a write that changes nothing). A delete then removes the
  history in its own statement; a write that waited finds the record gone and writes nothing.
- ArangoDB: a stream transaction locks whole collections, not one key, and any update of a record moves its ``attrRev``. Every
  statement that removes a record removes its history too, and every by-key delete of records removes their histories again once it
  has committed (at the provider's commit when the caller owns the transaction); a write checks the record again after it commits and
  removes its own document when the record is gone. One of the two always sees the other. What a crash between a commit and its
  second pass leaves is unreadable, since every read starts from records the reader may see, and the daily sweep removes it.
"""

from __future__ import annotations

import json
import zlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

RECORD_HISTORY = "recordHistory"
NEO4J_LABEL = "RecordHistory"

SCOPE_CONNECTOR = "connector"
SCOPE_ORG = "org"
SCOPES = (SCOPE_CONNECTOR, SCOPE_ORG)

#: Documents removed per statement by a purge or the sweep.
PURGE_PAGE = 5_000

# hBin's first byte: how the JSON after the revision is held.
_RAW = 0
_ZLIB = 1


_REVISION_BYTES = 8


class UnreadableHistoryError(ValueError):
    """A stored history in a form this code does not read: an unknown ``hBin`` format byte, or Neo4j's retired ``hDoc`` string
    (an unreleased earlier form). Raised, never read as "no history": a write would then insert over it or be refused for ever."""

    def __init__(self, form: str) -> None:
        super().__init__(f"a stored history is in an unreadable form: {form}")
        self.form = form


def neo4j_bytes(encoded: str, hrev: int) -> bytes:
    """``encoded`` (a document's JSON) and its revision as Neo4j's ``hBin``: a format byte, the revision, then the UTF-8 JSON,
    compressed when that is smaller. Neo4j keeps a string as it is, where the other stores compress the same JSON to about a
    third. The revision rides in the same property because Neo4j reads two properties of a node without one snapshot: a
    commit landing between them pairs a new ``hrev`` with the old document, and a write computed from that pair would pass
    the check and drop the events of the commit it did not see."""
    raw = encoded.encode()
    packed = zlib.compress(raw)
    form, body = (_ZLIB, packed) if len(packed) < len(raw) else (_RAW, raw)
    return bytes([form]) + hrev.to_bytes(_REVISION_BYTES, "big") + body


def from_neo4j_bytes(value: bytes | bytearray) -> tuple[dict[str, Any], int]:
    """The document an ``hBin`` holds, and its revision. Anything that does not decode is :class:`UnreadableHistoryError`, with its
    form: ``truncated`` (no full header), ``bad_revision`` (0: no write stores it), ``bad_payload`` (not zlib, not UTF-8, not
    JSON or not an object) or ``unknown_format_byte``. Never a fallback to the ``hrev`` property: that read is the torn pair."""
    if len(value) < 1 + _REVISION_BYTES:
        raise UnreadableHistoryError("truncated")
    if value[0] not in (_RAW, _ZLIB):
        raise UnreadableHistoryError("unknown_format_byte")
    hrev = int.from_bytes(value[1:1 + _REVISION_BYTES], "big")
    if hrev == 0:
        raise UnreadableHistoryError("bad_revision")
    body = bytes(value[1 + _REVISION_BYTES:])
    try:
        doc = json.loads((zlib.decompress(body) if value[0] == _ZLIB else body).decode())
    except (zlib.error, UnicodeDecodeError, ValueError) as e:
        raise UnreadableHistoryError("bad_payload") from e
    if not isinstance(doc, dict):
        raise UnreadableHistoryError("bad_payload")
    return doc, hrev


def check_scope(scope: str, connector_id: str | None) -> None:
    if scope not in SCOPES or (scope == SCOPE_CONNECTOR and not connector_id):
        raise ValueError("a history purge takes an org scope, or a connector scope with its connector")


def fit_budget(sizes: Sequence[tuple[str, int]], max_bytes: int) -> tuple[list[str], list[str]]:
    """The ids, in order, whose documents fit ``max_bytes`` together (the first always does), and the rest."""
    taken: list[str] = []
    total = 0
    for i, (record_id, n) in enumerate(sizes):
        if i and total + n > max_bytes:
            return taken, [r for r, _ in sizes[i:]]
        taken.append(record_id)
        total += n
    return taken, []
