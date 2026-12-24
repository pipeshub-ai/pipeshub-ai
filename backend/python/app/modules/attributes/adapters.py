"""Adapters from the record-metadata shapes (``app.models.record_metadata``) onto the one definition.

Expand step of expand-then-contract: the record-metadata schema registry and its callers keep working unchanged, and
anything that needs one vocabulary reads their schemas through these functions. Once every caller reads the catalog,
the record-metadata definition shapes can go.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.models.record_metadata import MetadataProvenance, PropertyType
from app.modules.attributes import keys
from app.modules.attributes.definition import (
    AttributeDefinition,
    AttributeType,
    Capabilities,
    Cardinality,
    ClaimMethod,
    ValueClass,
)

if TYPE_CHECKING:
    from app.models.record_metadata import MetadataSchema, PropertyDefinition

_TYPES = {
    PropertyType.STRING: (AttributeType.KEYWORD, Cardinality.ONE),
    PropertyType.STRING_LIST: (AttributeType.KEYWORD, Cardinality.MANY),
    PropertyType.INT: (AttributeType.NUMBER, Cardinality.ONE),
    PropertyType.FLOAT: (AttributeType.NUMBER, Cardinality.ONE),
    PropertyType.BOOL: (AttributeType.BOOL, Cardinality.ONE),
    PropertyType.DATETIME: (AttributeType.DATE, Cardinality.ONE),
    PropertyType.ENUM: (AttributeType.ENUM, Cardinality.ONE),
}

CLAIM_METHOD_OF_PROVENANCE = {
    MetadataProvenance.PROVIDED: ClaimMethod.CONNECTOR,
    MetadataProvenance.EXTRACTED: ClaimMethod.EXTRACTED,
}


def from_property(prop: PropertyDefinition, *, connector_id: str, connector_name: str) -> AttributeDefinition:
    """A record-metadata property as the definition of the key ``<connector_id>/<name>``."""
    attr_type, cardinality = _TYPES[prop.type]
    if prop.type is PropertyType.STRING and not prop.filterable and prop.searchable:
        # Searched but never filtered: free text, which the index never holds as an exact keyword.
        attr_type = AttributeType.TEXT
    return AttributeDefinition(
        key=keys.make_key(connector_id, prop.name), label=prop.display_label, type=attr_type,
        connector_name=connector_name, connector_id=connector_id,
        cardinality=cardinality,
        value_class=ValueClass.CLOSED if prop.type in (PropertyType.ENUM, PropertyType.BOOL) else None,
        enum_values=tuple((v, v) for v in prop.enum_values),
        semantic_label=prop.semantic_label or "",
        # A version stored before registration required it may be facetable without being filterable or retrievable;
        # a facet shows the value, so the facet is what goes, never the narrower flags.
        capabilities=Capabilities(filterable=prop.filterable,
                                  facetable=prop.facetable and prop.filterable and prop.retrievable, sortable=False,
                                  searchable=prop.searchable, retrievable=prop.retrievable),
        claim_methods=(ClaimMethod.CONNECTOR, ClaimMethod.EXTRACTED),
    )


def from_schema(schema: MetadataSchema, *, connector_id: str, connector_name: str) -> list[AttributeDefinition]:
    return [from_property(p, connector_id=connector_id, connector_name=connector_name) for p in schema.properties]
