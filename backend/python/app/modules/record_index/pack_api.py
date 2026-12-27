"""The public API of the domain-pack contract. A pack imports from here and nowhere else.

Everything in ``__all__`` is covered by the stability promise in ``docs/domain-packs.md``:
it changes only additively within a contract major version. Anything else in
``app.modules.record_index`` may change in any release.
"""

from __future__ import annotations

from app.modules.record_index.catalog import (
    ANY_SOURCE,
    AttributeDefinition,
    AttributeType,
    Visibility,
)
from app.modules.record_index.packs import (
    DOMAIN_PACK_CONTRACT_VERSION,
    DomainPack,
    GraphView,
    IncompatiblePack,
    KindRule,
    RelationshipResolver,
    check_pack,
    pack_attribute,
)

__all__ = [
    "ANY_SOURCE",
    "DOMAIN_PACK_CONTRACT_VERSION",
    "AttributeDefinition",
    "AttributeType",
    "DomainPack",
    "GraphView",
    "IncompatiblePack",
    "KindRule",
    "RelationshipResolver",
    "Visibility",
    "check_pack",
    "pack_attribute",
]
