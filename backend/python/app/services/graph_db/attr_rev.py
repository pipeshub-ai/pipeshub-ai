"""The fields the store sets on every write of a record: ``attrRev`` (a counter) and ``changedAt`` (the store's clock,
epoch ms).

Claim writers compare-and-set on ``attrRev`` (``compare_and_set_nodes``), and the projector's feed reads ``changedAt``.
Each store sets them in the statement that writes, whoever the writer is: a computed value of the ``records``
collection on ArangoDB (``ATTR_REV_COMPUTED_VALUES``), a trigger on PostgreSQL (graph_0046), and the record write
statements on Neo4j (``_cypher_attr_bump``). A caller never writes them; the providers drop them from a record payload,
since a document read and written back would carry a stale ``attrRev``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

#: Release switch. It was off in the release whose stored schemas first accept the fields and is on from the release after
#: it (expand, then write: a strict record schema of the release before would refuse a record that holds them, and so would
#: its validator on a read-modify-write). Off, ArangoDB gets no computed values and Neo4j's statements bump nothing;
#: PostgreSQL's trigger (graph_0046) fires only in a session where ``pipeshub.attr_rev_write`` is ``on``, which every app unit
#: and every migration transaction sets from this switch. The migrator does not import the app: ``backend/db/lib/release.py``
#: holds the same value, and a test keeps them equal. Turned off again, ArangoDB keeps the computed values it was given (a
#: build with the switch off never removes them), so its records go on counting while the other stores stop; nothing reads
#: the fields while the switch is off.
ATTR_REV_WRITE = True

ATTR_REV = "attrRev"
CHANGED_AT = "changedAt"
STORE_SET_FIELDS = (ATTR_REV, CHANGED_AT)

#: The claim fields of a record: written only by the claim writers (``app/modules/attributes/claims.py``) through
#: ``compare_and_set_nodes``, never by a whole-record replacement.
CLAIM_FIELDS = ("sourceAttributes", "extractedAttributes", "valuesAsOf", "sourceVersion")
#: A record's resolved values: the typed values the record index holds for it, kept beside the record so the graph can
#: filter and aggregate on them. They are an output of the index projection, never an input, so writing them must not move
#: ``attrRev`` or ``changedAt`` (the change feed would hand the record back and the projection would loop). Each store keeps
#: them where its bump does not reach:
#:   - PostgreSQL: the column ``RESOLVED_VALUES_COLUMN`` of the record's ``graph.nodes`` row, outside ``doc`` (the bump
#:     trigger fires on ``UPDATE OF doc``);
#:   - ArangoDB: a document of ``RECORD_VALUES`` keyed by the record's key, carrying ``orgId`` and ``connectorId`` (a computed
#:     value fires on every write of the ``records`` document); a delete of the record removes it in the same statement;
#:   - Neo4j: the properties ``RESOLVED_VALUE_PROPERTIES`` of the record node, written by a statement without the bump.
#: The Neo4j names are fixed: a property key name is database-wide, so one per attribute key would grow without bound.
RESOLVED_VALUES_COLUMN = "rv"
RECORD_VALUES = "recordValues"
RESOLVED_VALUE_PROPERTIES = (
    "rv_kw",                     # keywords, "key=canonical"
    "rv_nk", "rv_nv",            # numbers: keys and values, index-aligned
    "rv_dk", "rv_dv",            # dates (epoch ms): keys and values, index-aligned
    "rv_unknown", "rv_draft", "rv_extracted", "rv_corrected",
    "rvFence",                   # (projection epoch << 32) | attrRev of the projection that wrote them
    "rvHash",
)

#: The resolved values a projection writes for a record, beside ``rvFence`` and ``rvHash``: every write sets all of them (an
#: absent one as null), so a value the graph cleared is cleared here too.
RESOLVED_VALUE_NAMES = RESOLVED_VALUE_PROPERTIES[:-2]
RV_FENCE, RV_HASH = RESOLVED_VALUE_PROPERTIES[-2:]
_RV_NUMBER_LISTS = frozenset({"rv_nv", "rv_dv"})
_RV_ALIGNED = (("rv_nk", "rv_nv"), ("rv_dk", "rv_dv"))
#: A fence is a signed 64-bit number on every store (a Neo4j integer, a PostgreSQL bigint).
MAX_RV_FENCE = 2**63 - 1
#: A fence carries the ``attrRev`` it was built at in its low 32 bits, above them the projection's epoch.
_FENCE_REV_MASK = 2**32 - 1


def current_values(stored: dict[str, Any] | None, attr_rev: object) -> bool:
    """Whether resolved values ``stored`` were written at the record's ``attr_rev`` (absent counts as 0). Values of an earlier
    revision stay stored until the next projection replaces them, and a reader never takes them as the record's: on ArangoDB a
    claim write can also commit while the values of the revision before it are written, since that write only reads the record.
    """
    fence = _whole((stored or {}).get(RV_FENCE))
    if fence is None or (stored or {}).get(RV_HASH) is None:
        return False
    return fence & _FENCE_REV_MASK == (_whole(attr_rev) or 0)


def _whole(number: object) -> int | None:
    """``number`` as an int when it is a whole number (a JSON store may hand one back as a float), else ``None``."""
    if isinstance(number, bool):
        return None
    if isinstance(number, float) and number.is_integer():
        return int(number)
    return number if isinstance(number, int) else None

#: The most rows one page of the record index's feed, or one write of resolved values, holds.
FEED_PAGE_MAX = 1000


def feed_page(limit: int) -> int:
    """``limit`` as a page size of the feed; ``ValueError`` outside ``1..FEED_PAGE_MAX`` (a page cut short would read as the end)."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= FEED_PAGE_MAX:
        raise ValueError(f"a page of the record feed holds 1 to {FEED_PAGE_MAX} rows")
    return limit


def resolved_values_batch(rows: Sequence[ResolvedValuesRow]) -> list[ResolvedValuesRow]:
    """``rows`` in key order (the order every store locks in); ``ValueError`` on too many rows or two of one record."""
    if len(rows) > FEED_PAGE_MAX:
        raise ValueError(f"at most {FEED_PAGE_MAX} resolved values rows are written at once")
    ordered = sorted(rows, key=lambda row: row.key)
    if any(a.key == b.key for a, b in zip(ordered, ordered[1:])):
        raise ValueError("two resolved values rows name one record")
    return ordered


@dataclass(frozen=True)
class ResolvedValuesRow:
    """One record's resolved values for ``IGraphDBProvider.write_resolved_values``: written only while the record's ``attrRev``
    is still ``attr_rev`` (absent counts as 0) and no newer ``fence`` wrote them, and skipped when ``rv_hash`` is already stored
    at a fence of the same ``attrRev`` (``rewrites``).

    ``values`` holds names of ``RESOLVED_VALUE_NAMES`` only; a name left out is written as null. Raises ``ValueError`` on
    anything else, before any store sees it: on Neo4j the names become property keys, which are database-wide.
    """

    key: str
    connector_id: str
    attr_rev: int
    fence: int
    rv_hash: str
    values: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key or not isinstance(self.connector_id, str) or not self.connector_id:
            raise ValueError("a resolved values row names its record and connector")
        for name, number in (("attr_rev", self.attr_rev), ("fence", self.fence)):
            if isinstance(number, bool) or not isinstance(number, int) or not 0 <= number <= MAX_RV_FENCE:
                raise ValueError(f"{name} is an integer from 0 to 2**63 - 1")
        if self.fence & _FENCE_REV_MASK != self.attr_rev:
            raise ValueError("fence carries attr_rev in its low 32 bits")
        if not isinstance(self.rv_hash, str) or not self.rv_hash:
            raise ValueError("rv_hash is a non-empty string")
        if unknown := sorted(set(self.values) - set(RESOLVED_VALUE_NAMES)):
            raise ValueError(f"not resolved value names: {unknown}")
        for name, value in self.values.items():
            if value is None:
                continue
            if not isinstance(value, list) or not all(_rv_item_ok(name, item) for item in value):
                raise ValueError(f"{name} is a list of {'numbers' if name in _RV_NUMBER_LISTS else 'strings'}, or null")
        for keys, numbers in _RV_ALIGNED:
            if len(self.values.get(keys) or []) != len(self.values.get(numbers) or []):
                raise ValueError(f"{keys} and {numbers} are index-aligned")

    def stored(self) -> dict[str, Any]:
        """The record's resolved values as every store keeps them: all of ``RESOLVED_VALUE_PROPERTIES``."""
        return {**{name: self.values.get(name) for name in RESOLVED_VALUE_NAMES}, RV_FENCE: self.fence, RV_HASH: self.rv_hash}


def rewrites(stored: dict[str, Any] | None, row: ResolvedValuesRow) -> bool:
    """Whether every store writes ``row`` over the resolved values ``stored`` of a record whose ``attrRev`` is
    ``row.attr_rev``: no newer fence wrote them, and they differ or were written at another revision. A record that moved
    on with the same values (a change no key reads) still needs its fence moved, or ``current_values`` would never take
    them as the record's again; an equal hash at the same revision (only the projection epoch moved) is skipped."""
    fence = _whole((stored or {}).get(RV_FENCE))
    if fence is None:
        return True
    if fence > row.fence:
        return False
    return (stored or {}).get(RV_HASH) != row.rv_hash or fence & _FENCE_REV_MASK != row.attr_rev


def _rv_item_ok(name: str, item: object) -> bool:
    if name in _RV_NUMBER_LISTS:
        return not isinstance(item, bool) and isinstance(item, (int, float)) and math.isfinite(item)
    return isinstance(item, str)


#: What a whole-record replacement (``update_node_if_match``) keeps from the stored record on every store: the counter counts on,
#: the claims stay, and so do the resolved values (only Neo4j keeps them on the record itself; the other stores hold them
#: outside the replaced document). A replacement payload that carries a claim field is refused, since the stored one would win
#: silently.
RECORD_FIELDS_A_REPLACE_KEEPS = (*STORE_SET_FIELDS, *CLAIM_FIELDS, *RESOLVED_VALUE_PROPERTIES)


def refuse_claims_in_replacement(collection: str, node: dict) -> None:
    """Raise ``ValueError`` when ``node``, a whole replacement of a ``records`` document, carries a claim field."""
    if collection == "records" and (carried := sorted(f for f in CLAIM_FIELDS if f in node)):
        raise ValueError(f"a record replacement cannot carry the claim fields {carried}: write them through the claim writers")

#: ``computedValues`` of the ArangoDB ``records`` collection. ``@doc`` is the document as written (an update's merge), so
#: a payload without ``attrRev`` counts on from the stored value.
ATTR_REV_COMPUTED_VALUES = [
    {"name": ATTR_REV, "expression": "RETURN (IS_NUMBER(@doc.attrRev) ? @doc.attrRev : 0) + 1",
     "computeOn": ["insert", "update", "replace"], "overwrite": True, "failOnWarning": False, "keepNull": True},
    {"name": CHANGED_AT, "expression": "RETURN DATE_NOW()",
     "computeOn": ["insert", "update", "replace"], "overwrite": True, "failOnWarning": False, "keepNull": True},
]


def without_store_set(doc: dict) -> dict:
    """``doc`` without the store-set fields (the same object when it has none)."""
    if not any(name in doc for name in STORE_SET_FIELDS):
        return doc
    return {k: v for k, v in doc.items() if k not in STORE_SET_FIELDS}
