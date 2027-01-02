"""Building a record's index document from what the graph holds.

Core fields (``app.modules.retrieval.record_fields``) are keyed by their plain
name (``status``); catalog attributes by their catalog key (``<scope>/<id>``,
always with a ``/``), so the two never collide. Value fields are stored upper
case and text fields lower case: a query compares both without case, and the
index compares exactly, so the case is decided once, here.

A restricted or row-only attribute is never written: until field grants exist a
value the source hides per user must not reach any index a filter reads.
Every value goes through ``app.modules.attributes.canonical``, as the graph
evaluator's do, so the two paths compare alike.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.modules.attributes.canonical import (
    MAX_KEYWORD_CHARS,
    canonical_bool,
    canonical_epoch_ms,
    canonical_keyword,
    canonical_number,
    index_keyword,
)
from app.modules.attributes.claims import MAX_STORED_VALUES, is_unreadable
from app.modules.attributes.resolver import canonical_claim_value
from app.modules.record_index.catalog import (
    AttributeDefinition,
    AttributeType,
)
from app.modules.retrieval.record_fields import FIELDS, FieldKind, Store
from app.modules.retrieval.record_query.evaluate import (
    field_value,
    keyword_case,
    reads_page,
    reads_pull_request,
)
from app.services.vector_db.record_index import (
    ELEMENT_KEY,
    ELEMENT_VALUE,
    RecordIndexDocument,
    kw_term,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.modules.record_index.catalog import AttributeCatalog

#: Values kept per core list field of one record; a longer one is cut (and counted by the caller). A catalog key's list
#: is never cut: one longer than this same bound, holding an item that is not a value of the key's type, or stored as
#: the unreadable marker is not whole (``resolver.canonical_claim_value``), so no part of it is indexed as the whole.
MAX_VALUES_PER_ATTRIBUTE = MAX_STORED_VALUES
# MAX_KEYWORD_CHARS is exported as the bound on every stored keyword; a longer value is stored by index_keyword.
__all__ = ["CORE_FIELDS", "MAX_KEYWORD_CHARS", "MAX_VALUES_PER_ATTRIBUTE", "BuildNotes", "build_document", "core_keys",
           "epoch_ms", "keyword_case", "keyword_terms"]

#: Core fields the document carries: every stored or derived field except people, organisations,
#: links and the container (which the access fields already hold).
# A parent is kept only once the asker's access check admits it; one index document serves every asker.
# Not a pull request's own fields: a document projected before they were written holds none, which an index-served
# filter would read as none. They stay served from the graph.
CORE_FIELDS = tuple(f for f in FIELDS.values()
                    if f.store not in (Store.EDGE, Store.PARENT, Store.PULL_REQUEST) and f.name != "container")


@dataclass
class BuildNotes:
    """What building left out, for the caller's log and metrics; never record content."""

    values_cut: int = 0
    restricted_skipped: int = 0
    unknown_attributes: int = 0
    unreadable_values: int = 0
    # Catalog values not read whole (a source's marker, a list past the bound or with an item not of the key's type).
    values_not_whole: int = 0


def _keyword(value: object, kind: FieldKind | None) -> str | None:
    text = canonical_keyword(value, keyword_case(kind))
    return None if text is None else index_keyword(text)


def epoch_ms(value: object) -> int | None:
    """Epoch ms from epoch ms or an ISO date/datetime string (a date alone is midnight UTC)."""
    return canonical_epoch_ms(value)


def keyword_terms(key: str, values: Iterable[object], kind: FieldKind | None = None) -> list[str]:
    """The index terms a membership condition on ``key`` asks for, canonicalised as documents are."""
    return sorted({kw_term(key, k) for v in values if (k := _keyword(v, kind)) is not None})


class _Builder:
    def __init__(self, notes: BuildNotes) -> None:
        self.kw: list[str] = []
        self.num: list[dict[str, Any]] = []
        self.date: list[dict[str, Any]] = []
        self.notes = notes

    def add(self, key: str, attr_type: AttributeType, raw: object, kind: FieldKind | None = None) -> None:
        values = raw if isinstance(raw, (list, tuple, set)) else [raw]
        values = [v for v in values if v is not None]
        if len(values) > MAX_VALUES_PER_ATTRIBUTE:
            self.notes.values_cut += len(values) - MAX_VALUES_PER_ATTRIBUTE
            values = values[:MAX_VALUES_PER_ATTRIBUTE]
        for v in values:
            if attr_type in _KEYWORD_TYPES:
                text = _keyword(v, kind)
                if text is not None:
                    self.kw.append(kw_term(key, text))
                    continue
            elif attr_type is AttributeType.BOOL:
                flag = canonical_bool(v)
                if flag is not None:
                    self.kw.append(kw_term(key, "true" if flag else "false"))
                    continue
            elif attr_type is AttributeType.NUMBER:
                number = canonical_number(v)
                if number is not None:
                    self.num.append({ELEMENT_KEY: key, ELEMENT_VALUE: number})
                    continue
            elif attr_type is AttributeType.DATE:
                ms = epoch_ms(v)
                # Qdrant and Redis compare a date as a double, and the document's canonical digest has no exact number
                # for an integer past 2**53, so such a date (beyond any calendar) is unreadable, not filterable.
                if ms is not None and abs(ms) <= _MAX_EXACT_MS:
                    self.date.append({ELEMENT_KEY: key, ELEMENT_VALUE: ms})
                    continue
            self.notes.unreadable_values += 1


_MAX_EXACT_MS = 2**53

#: Types stored as exact keywords: an enum's option id, a person's or record's source form, as given.
_KEYWORD_TYPES = frozenset({AttributeType.KEYWORD, AttributeType.ENUM, AttributeType.PERSON, AttributeType.REFERENCE})

_KIND_TYPE = {FieldKind.VALUE: AttributeType.KEYWORD, FieldKind.TEXT: AttributeType.KEYWORD,
              FieldKind.DATE: AttributeType.DATE, FieldKind.NUMBER: AttributeType.NUMBER}


def _whole(definition: AttributeDefinition, raw: object) -> bool:
    """Whether ``raw`` is the source's value whole, as the projector's resolution reads it. A list of no item or only
    empty ones is whole: the record holds no value. A single value the builder cannot read is counted there."""
    if is_unreadable(raw):
        return False
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return True
    if all(v is None or (isinstance(v, str) and not v.strip()) for v in raw):
        return True
    return canonical_claim_value(definition, raw) is not None


def build_document(
    row: Mapping[str, Any],
    *,
    org_id: str,
    record_version: int,
    access: Mapping[str, Any],
    catalog: AttributeCatalog | None = None,
    source_attributes: Mapping[str, Any] | None = None,
    notes: BuildNotes | None = None,
) -> RecordIndexDocument:
    """``row`` is a record query row (``get_record_query_rows``); ``source_attributes`` maps catalog
    keys to the record's raw values; ``access`` is the scope payload the record's points carry."""
    notes = notes if notes is not None else BuildNotes()
    builder = _Builder(notes)
    full = dict(row)
    for f in CORE_FIELDS:
        if reads_pull_request(full, f.name) or reads_page(full, f.name):
            # A pull request's labels, milestone and dates, and a page's labels: a document projected before the record
            # query read them holds none, and an index-served filter would read that as no value. They stay served from
            # the graph until the document schema is raised with a projector that re-projects older documents on its own.
            continue
        builder.add(f.name, _KIND_TYPE[f.kind], field_value(full, f.name), f.kind)
    for key, raw in (source_attributes or {}).items():
        definition: AttributeDefinition | None = catalog.get(key) if catalog is not None else None
        if definition is None:
            notes.unknown_attributes += 1
            continue
        if not definition.askable:
            notes.restricted_skipped += 1
            continue
        if definition.type is AttributeType.TEXT:
            # Free text is searched, never filtered: it has no place among exact keywords.
            continue
        if not _whole(definition, raw):
            notes.values_not_whole += 1
            continue
        builder.add(definition.key, definition.type, raw)
    return RecordIndexDocument(
        org_id=org_id, record_id=str(row["_key"]), record_version=int(record_version),
        connector_id=str(row.get("connectorId") or ""), connector_name=str(row.get("connectorName") or ""),
        record_type=str(row.get("recordType") or ""), attr_kw=sorted(set(builder.kw)),
        attr_num=builder.num, attr_date=builder.date, access=dict(access),
    )


def core_keys() -> Iterable[str]:
    return (f.name for f in CORE_FIELDS)
