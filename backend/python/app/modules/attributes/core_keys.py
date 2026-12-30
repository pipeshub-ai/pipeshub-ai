"""The registry-owned ``*/`` keys (ontology ``core/1``): concepts at least three of the reference sources carry natively
or by an obvious mapping, expanded at plan time to the source keys mapped onto them.

UNFROZEN: names and the set itself may change until the ontology's names are settled, so they ship as
changeable names and every reader goes through this module. Concepts with per-org semantics (deal stage, SLA, sprint)
belong to packs, under ``*/<pack>.<field_id>``.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING

from app.modules.attributes import keys
from app.modules.attributes.definition import (
    AttributeDefinition,
    AttributeType,
    ClaimMethod,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

CORE_ONTOLOGY_VERSION = "core/1"
_ORIGIN = "pack:core"

_RESOLUTIONS = (("completed", "Completed"), ("wont_do", "Won't do"), ("duplicate", "Duplicate"),
                ("cannot_reproduce", "Cannot reproduce"), ("obsolete", "Obsolete"))


def _key(field_id: str, label: str, attr_type: AttributeType, description: str, **extra: object) -> AttributeDefinition:
    return AttributeDefinition(
        key=keys.core_key(field_id), label=label, type=attr_type, connector_name="", connector_id=keys.ANY_SOURCE,
        origin=_ORIGIN, description=description,
        claim_methods=(ClaimMethod.CONNECTOR, ClaimMethod.EXTRACTED, ClaimMethod.CORRECTION), **extra,  # type: ignore[arg-type]
    )


CORE_KEYS: Mapping[str, AttributeDefinition] = MappingProxyType({d.key: d for d in (
    _key("resolution", "Resolution", AttributeType.ENUM, "why a work item was closed", enum_values=_RESOLUTIONS),
    _key("severity", "Severity", AttributeType.KEYWORD, "impact of an issue, distinct from its priority"),
    _key("started_at", "Started at", AttributeType.DATE, "when work on an item started"),
    _key("team", "Team", AttributeType.KEYWORD, "the team that owns an item"),
    _key("environment", "Environment", AttributeType.KEYWORD, "where an issue occurs: production, staging, ..."),
    _key("product", "Product", AttributeType.KEYWORD, "the product line or area an item is about"),
)})


def is_core_key(key: str) -> bool:
    return key in CORE_KEYS
