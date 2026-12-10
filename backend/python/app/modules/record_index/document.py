"""Building a record's index document from what the graph holds.

Core fields (``app.modules.retrieval.record_fields``) are keyed by their plain
name (``status``); catalog attributes by their catalog key (``<scope>/<id>``,
always with a ``/``), so the two never collide. Value fields are stored upper
case and text fields lower case: a query compares both without case, and the
index compares exactly, so the case is decided once, here.

A restricted attribute is never written: until field grants exist a
value the source hides per user must not reach any index a filter reads.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from app.modules.record_index.catalog import (
    AttributeDefinition,
    AttributeType,
    Visibility,
)
from app.modules.retrieval.record_fields import FIELDS, FieldKind, Store
from app.modules.retrieval.record_query.evaluate import field_value
from app.services.vector_db.record_index import (
    ELEMENT_KEY,
    ELEMENT_VALUE,
    RecordIndexDocument,
    kw_term,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.modules.record_index.catalog import AttributeCatalog

#: Values kept per keyword attribute of one record; a multi-select past it is cut (and counted by the caller).
MAX_VALUES_PER_ATTRIBUTE = 100
#: Characters kept of one keyword value; the index matches values exactly, so a longer one is cut, not hashed.
MAX_KEYWORD_CHARS = 256

#: Core fields the document carries: every stored or derived field except people, organisations,
#: links and the container (which the access fields already hold).
CORE_FIELDS = tuple(f for f in FIELDS.values() if f.store is not Store.EDGE and f.name != "container")


@dataclass
class BuildNotes:
    """What building left out, for the caller's log and metrics; never record content."""

    values_cut: int = 0
    restricted_skipped: int = 0
    unknown_attributes: int = 0
    unreadable_values: int = 0


def _keyword(value: object, kind: FieldKind | None) -> str | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    text = str(value).strip()
    if not text:
        return None
    text = text.upper() if kind is FieldKind.VALUE else text.lower() if kind is FieldKind.TEXT else text
    return text[:MAX_KEYWORD_CHARS]


def _number(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def epoch_ms(value: object) -> int | None:
    """Epoch ms from epoch ms or an ISO date/datetime string (a date alone is midnight UTC)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value) if math.isfinite(value) else None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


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
            if attr_type is AttributeType.KEYWORD:
                text = _keyword(v, kind)
                if text is not None:
                    self.kw.append(kw_term(key, text))
                    continue
            elif attr_type is AttributeType.NUMBER:
                number = _number(v)
                if number is not None:
                    self.num.append({ELEMENT_KEY: key, ELEMENT_VALUE: number})
                    continue
            else:
                ms = epoch_ms(v)
                if ms is not None:
                    self.date.append({ELEMENT_KEY: key, ELEMENT_VALUE: ms})
                    continue
            self.notes.unreadable_values += 1


_KIND_TYPE = {FieldKind.VALUE: AttributeType.KEYWORD, FieldKind.TEXT: AttributeType.KEYWORD,
              FieldKind.DATE: AttributeType.DATE, FieldKind.NUMBER: AttributeType.NUMBER}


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
    for f in CORE_FIELDS:
        builder.add(f.name, _KIND_TYPE[f.kind], field_value(dict(row), f.name), f.kind)
    for key, raw in (source_attributes or {}).items():
        definition: AttributeDefinition | None = catalog.get(key) if catalog is not None else None
        if definition is None:
            notes.unknown_attributes += 1
            continue
        if definition.visibility is not Visibility.RECORD:
            notes.restricted_skipped += 1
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
