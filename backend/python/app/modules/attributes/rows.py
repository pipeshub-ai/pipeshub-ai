"""A definition as a stored row, in the catalog's v2 pages.

A row holds the 1.0 fields under their 1.0 names, so a release that reads only those still reads the row, and every
later field only when it differs from its default, so a page of plain connector fields stays as small as a 1.0 page.
Reading is strict: an unknown type or a malformed field is a load error, never a silently dropped definition (a
dropped one would answer "no such attribute" for a field that exists).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.modules.attributes.definition import (
    ApplicabilityContext,
    AttributeDefinition,
    AttributeType,
    Capabilities,
    Cardinality,
    ClaimMethod,
    DefinitionStatus,
    InvalidAttribute,
    Subject,
    ValueClass,
    Visibility,
)

_DEFAULT = AttributeDefinition(key="x/y", label="x", type=AttributeType.KEYWORD, connector_name="", connector_id="x")


class CatalogRowError(ValueError):
    """A stored row this release cannot read."""


def definition_to_row(d: AttributeDefinition) -> dict[str, Any]:
    row: dict[str, Any] = {"key": d.key, "label": d.label, "type": d.type.value, "connectorName": d.connector_name,
                           "connectorId": d.connector_id, "origin": d.origin, "description": d.description,
                           "visibility": d.visibility.value, "aliases": list(d.aliases)}
    extra: dict[str, Any] = {
        "hiddenAliases": list(d.hidden_aliases), "subject": d.subject.value, "cardinality": d.cardinality.value,
        "valueClass": d.value_class.value if d.value_class else None,
        "enumValues": [list(pair) for pair in d.enum_values], "unit": d.unit, "semanticLabel": d.semantic_label,
        "capabilities": vars(d.capabilities).copy() if d.capabilities else None,
        "claimMethods": [m.value for m in d.claim_methods], "rowOnly": d.row_only, "volatile": d.volatile,
        "history": d.history, "applicability": [c.to_row() for c in d.applicability], "valuesChunk": d.values_chunk,
        "status": d.status.value, "supersedes": d.supersedes,
    }
    row.update({k: v for k, v in extra.items() if v != _DEFAULTS[k]})
    return row


def _defaults() -> dict[str, Any]:
    d = _DEFAULT
    return {"hiddenAliases": [], "subject": d.subject.value, "cardinality": d.cardinality.value, "valueClass": None,
            "enumValues": [], "unit": "", "semanticLabel": "", "capabilities": None,
            "claimMethods": [m.value for m in d.claim_methods], "rowOnly": False, "volatile": False, "history": False,
            "applicability": [], "valuesChunk": 0, "status": d.status.value, "supersedes": ""}


_DEFAULTS = _defaults()


def _strings(value: object, name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise CatalogRowError(f"{name} is not a list of text")
    return tuple(value)


def _list(row: Mapping[str, Any], name: str, default: list[Any] | None = None) -> list[Any]:
    """Only an absent or null field takes the default: an empty list may mean something the default does not."""
    value = row.get(name)
    if value is None:
        return list(default or [])
    if not isinstance(value, list):
        raise CatalogRowError(f"{name} is not a list")
    return value


def _flag(row: Mapping[str, Any], name: str) -> bool:
    value = row.get(name, False)
    if not isinstance(value, bool):
        raise CatalogRowError(f"{name} is not a boolean")
    return value


def _capabilities(value: object) -> Capabilities | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise CatalogRowError("capabilities is not an object")
    return Capabilities(**value)


def _count(value: object, name: str) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise CatalogRowError(f"{name} is not a whole number")
    return value


def definition_from_row(row: object) -> AttributeDefinition:
    if not isinstance(row, Mapping):
        raise CatalogRowError("a catalog row is not an object")
    try:
        return AttributeDefinition(
            key=str(row["key"]), label=str(row["label"]), type=AttributeType(row["type"]),
            connector_name=str(row.get("connectorName") or ""), connector_id=str(row["connectorId"]),
            origin=str(row.get("origin") or "connector"), description=str(row.get("description") or ""),
            visibility=Visibility(row.get("visibility") or Visibility.RECORD.value),
            aliases=_strings(_list(row, "aliases"), "aliases"),
            hidden_aliases=_strings(_list(row, "hiddenAliases"), "hiddenAliases"),
            subject=Subject(row.get("subject") or Subject.RECORD.value),
            cardinality=Cardinality(row.get("cardinality") or Cardinality.ONE.value),
            value_class=ValueClass(row["valueClass"]) if row.get("valueClass") else None,
            enum_values=tuple((str(a), str(b)) for a, b in _list(row, "enumValues")),
            unit=str(row.get("unit") or ""), semantic_label=str(row.get("semanticLabel") or ""),
            capabilities=_capabilities(row.get("capabilities")),
            claim_methods=tuple(ClaimMethod(m) for m in _list(row, "claimMethods", [ClaimMethod.CONNECTOR.value])),
            row_only=_flag(row, "rowOnly"), volatile=_flag(row, "volatile"), history=_flag(row, "history"),
            applicability=tuple(ApplicabilityContext.from_row(c) for c in _list(row, "applicability")),
            values_chunk=_count(row.get("valuesChunk"), "valuesChunk"),
            status=DefinitionStatus(row.get("status") or DefinitionStatus.ACTIVE.value),
            supersedes=str(row.get("supersedes") or ""),
        )
    except CatalogRowError:
        raise
    except (KeyError, ValueError, TypeError, InvalidAttribute) as exc:
        raise CatalogRowError(f"catalog row unreadable ({type(exc).__name__})") from exc
