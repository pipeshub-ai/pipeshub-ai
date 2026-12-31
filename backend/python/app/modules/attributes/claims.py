"""Claim fields on a subject's node, and the one way to write them: compare-and-set on ``attrRev``.

On the node:

- ``sourceAttributes``: the connector's claims, ``{key: value}``;
- ``extractedAttributes``: extractors' claims, ``{extractor: {key: [claim]}}``;
- ``valuesAsOf``: ``{chunk: sourceVersion, "g<chunk>": type generation}``, the source version at which each values
  chunk was read and the catalog's type generation it was read under (``values_pass.connector_stale``);
- ``sourceVersion``: the source's own version stamp, written by the connector's upsert with the core fields;
- ``attrRev`` and ``changedAt``: set by the store on every write of a record, in the statement that writes (a computed
  value on ArangoDB, a trigger on PostgreSQL, the statement itself on Neo4j). No caller writes them.

The three maps are JSON text: Neo4j cannot hold a map as a property, and one encoding keeps the stores equal.

A value in ``sourceAttributes`` is a scalar, a list of scalars, or the unreadable marker ``{"$unreadable": <reason>}``
(``unreadable``): the source has a value for the key on this record that could not be read whole. Leaving the key out
instead would read as "the record holds no value" and count the record as empty for ``missing`` and as a miss for
every ``in``; storing the part that was read would answer as if it were the whole list. Every reader answers the marker
as unknown (``resolver.resolve``).

A claim writer reads the node, computes its change from what it read, and writes under ``attrRev == read``. A write
that lands in between bumps ``attrRev``, so the writer's change is refused and recomputed from the new node, never
written over it. The connector's upsert never writes a claim map, so it cannot overwrite one either.
"""

from __future__ import annotations

import json
import logging
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

from app.services.graph_db.attr_rev import (
    ATTR_REV,
    RESOLVED_VALUE_PROPERTIES,
    STORE_SET_FIELDS,
)
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

SOURCE_VERSION = "sourceVersion"
VALUES_AS_OF = "valuesAsOf"
SOURCE_ATTRIBUTES = "sourceAttributes"
EXTRACTED_ATTRIBUTES = "extractedAttributes"

#: Fields only claim writers write.
CLAIM_MAPS = (SOURCE_ATTRIBUTES, EXTRACTED_ATTRIBUTES, VALUES_AS_OF)
#: What ``strip_claims`` removes: values that may be gated per field (the claim maps, and the resolved values Neo4j keeps on
#: the record node, which hold restricted values too), and the write machinery.
STRIPPED = (*CLAIM_MAPS, SOURCE_VERSION, *STORE_SET_FIELDS, *RESOLVED_VALUE_PROPERTIES)

#: Rounds of read-and-write per call before the write gives up.
MAX_CAS_RETRIES = 5

#: Values one record holds for one key at most. A longer list is stored as the unreadable marker, never as its first
#: part: the index keeps no more than this many terms per key, and the graph and the index must answer alike. Every
#: writer of ``sourceAttributes`` goes through the connector kit or bounds its lists at this or fewer
#: (``tests/unit/connectors/attributes/test_source_attribute_writers.py``): the resolver reads a longer list as unknown,
#: while the stores' prune reads its text as a known miss, so another writer would make their counts disagree.
MAX_STORED_VALUES = 100

#: The one field of the unreadable marker. No value can hold it: a stored value is a scalar or a list of scalars.
UNREADABLE = "$unreadable"
#: The marker as a claim map's stored text holds it (``encode_map``), for a store-side prune that must keep every record
#: holding one.
UNREADABLE_NEEDLE = f'"{UNREADABLE}":'


class Unreadable(str, Enum):
    """Why a record's value for a key could not be read whole."""

    #: The source returned part of a list and the rest was not read.
    CUT = "cut"
    #: The list is longer than ``MAX_STORED_VALUES``.
    OVER_CAP = "over_cap"
    #: The value, or an item of it, could not be read.
    READ_FAILED = "read_failed"
    #: The value names a group of people, which no stored form holds.
    GROUP = "group"
    #: The source said its own computation of the value was not complete.
    INCOMPLETE = "incomplete"


def unreadable(reason: Unreadable) -> dict[str, str]:
    """The marker stored in place of a value that could not be read whole."""
    return {UNREADABLE: Unreadable(reason).value}


def is_unreadable(value: object) -> bool:
    """Whether a stored value is the unreadable marker, whatever its reason (a reason added later still reads as one)."""
    return isinstance(value, Mapping) and UNREADABLE in value


def unreadable_reason(value: object) -> Unreadable | None:
    """The marker's reason; None for a value that is not a marker or a reason this build does not know."""
    if not is_unreadable(value):
        return None
    try:
        return Unreadable(value[UNREADABLE])  # type: ignore[index]
    except (ValueError, TypeError):
        return None


class ClaimsUnreadable(ValueError):
    """A stored claim map is not a JSON object. Read as empty, a write would clear every claim it holds."""

    def __init__(self, field_name: str) -> None:
        super().__init__(f"{field_name} is not a JSON object")
        self.field_name = field_name


class ClaimWriteConflict(RuntimeError):
    """Some nodes were still changing after ``MAX_CAS_RETRIES`` rounds; the job retries them later."""

    def __init__(self, writer: str, pending: int) -> None:
        super().__init__(f"{writer}: {pending} node(s) still changing after {MAX_CAS_RETRIES} retries")
        self.writer = writer
        self.pending = pending


def decode_map(node: Mapping[str, Any], field_name: str) -> dict[str, Any]:
    """The claim map ``field_name`` of ``node``; ``{}`` when absent."""
    raw = node.get(field_name)
    if raw is None or raw == "":
        return {}
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        value = json.loads(raw) if isinstance(raw, (str, bytes)) else None
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise ClaimsUnreadable(field_name)
    return value


def _nfc(value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, Mapping):
        return {_nfc(k): _nfc(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_nfc(v) for v in value]
    return value


def encode_map(value: Mapping[str, Any]) -> str | None:
    """The stored text of a claim map, its text in NFC; ``None`` (the field is removed) when it is empty.

    Every writer of a claim map uses this one encoding. A store's prune looks for a wanted value in this text, and the
    reader compares values in NFC (``canonical``): a value written in another form (KELVIN SIGN for "K", or a JSON escape)
    would hold the value the reader matches while the text the prune reads does not."""
    if not value:
        return None
    return json.dumps(_nfc(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def strip_claims(row: Mapping[str, Any]) -> dict[str, Any]:
    """``row`` without claim maps or write machinery: what may leave the engine for a reader.

    A claim map holds every field the source sent, including ones gated by a field grant the reader may not hold, so it
    never travels with a record; values reach a reader only through the planner, per visible key."""
    return {k: v for k, v in row.items() if k not in STRIPPED}


def node_key(node: Mapping[str, Any]) -> str | None:
    key = node.get("_key") or node.get("id")
    return str(key) if key is not None else None


@dataclass
class ClaimWriteOutcome:
    written: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    cas_retries: int = 0


#: ``(key, node) -> updates``: the change to write, computed from the node as read; ``None`` or ``{}`` writes nothing.
Mutation = Callable[[str, Mapping[str, Any]], "Mapping[str, Any] | None"]


async def write_claims(
    graph: IGraphDBProvider,
    collection: str,
    keys: Iterable[str],
    mutate: Mutation,
    *,
    writer: str,
) -> ClaimWriteOutcome:
    """Read each node, compute its change with ``mutate`` and write it under ``attrRev`` as read, in one statement per
    round; a refused node is read and computed again, up to ``MAX_CAS_RETRIES`` rounds.

    A node that is gone is reported in ``missing``, not written. A failed read or write raises (an outage is not "no such
    node"); so does ``mutate``.

    Raises:
        ClaimWriteConflict: nodes still refused after the last round.
        ValueError: ``mutate`` named ``attrRev`` or ``changedAt``.
    """
    outcome = ClaimWriteOutcome()
    pending = list(dict.fromkeys(keys))
    for attempt in range(MAX_CAS_RETRIES + 1):
        if not pending:
            break
        if attempt:
            outcome.cas_retries += 1
        nodes = await graph.get_nodes_to_compare_and_set(collection, pending)
        by_key = {k: n for n in nodes if (k := node_key(n)) is not None}
        rows: list[tuple[str, Mapping[str, Any], Any]] = []
        for key in pending:
            node = by_key.get(key)
            if node is None:
                outcome.missing.append(key)
                continue
            updates = mutate(key, node)
            if not updates:
                outcome.unchanged.append(key)
                continue
            if any(f in updates for f in STORE_SET_FIELDS):
                raise ValueError("attrRev and changedAt are set by the store")
            rows.append((key, dict(updates), node.get(ATTR_REV)))
        if not rows:
            pending = []
            break
        applied = set(await graph.compare_and_set_nodes(collection, ATTR_REV, rows))
        outcome.written.extend(k for k, _, _ in rows if k in applied)
        pending = [k for k, _, _ in rows if k not in applied]
    if pending:
        log_event(logger, "claims.write.conflict", level=logging.WARNING, writer=writer, pending=len(pending),
                  cas_retries=outcome.cas_retries)
        raise ClaimWriteConflict(writer, len(pending))
    log_event(logger, "claims.write.end", level=logging.DEBUG, writer=writer, records=len(outcome.written),
              missing=len(outcome.missing), cas_retries=outcome.cas_retries)
    return outcome
