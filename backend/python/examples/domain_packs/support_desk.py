"""A minimal domain pack: a support desk layer over help-desk and CRM tools.

It shows each part of the contract once, using only ``app.modules.record_index.pack_api``:

* two attributes every source can carry (``*/first_response_hours``, ``*/escalation_level``);
* one kind, ``support_case``, held as tickets in help desks and as cases in a CRM;
* one relation, ``support_desk.escalated_to``: the records a case was escalated to, by its record links;
* an optional alias: ``urgency`` as another name for the core ``priority`` field.

Copy it as the starting point of a new pack, and keep ``check_pack(pack)`` passing in its tests.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.modules.record_index.pack_api import (
    DOMAIN_PACK_CONTRACT_VERSION,
    AttributeDefinition,
    AttributeType,
    GraphView,
    KindRule,
    RelationshipResolver,
    pack_attribute,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

NAME = "support_desk"
#: Record link types a help desk uses when one case is handed on to another team's item.
ESCALATION_LINKS = ("ESCALATED_TO", "LINKED_TO")
_HELP_DESKS = frozenset({"ZENDESK", "SERVICENOW", "FRESHDESK"})
_CRMS = frozenset({"SALESFORCE"})


class EscalatedTo:
    """The records each case was escalated to. Reads only through ``graph``, so it sees only what the asker may read."""

    async def resolve(self, record_ids: Sequence[str], graph: GraphView) -> set[str]:
        linked = await graph.linked(record_ids, ESCALATION_LINKS)
        return {target for targets in linked.values() for target in targets} - set(record_ids)


class SupportDeskPack:
    name = NAME
    contract_version = DOMAIN_PACK_CONTRACT_VERSION

    def attributes(self, org_id: str) -> list[AttributeDefinition]:
        return [
            pack_attribute(NAME, "first_response_hours", "First response hours", AttributeType.NUMBER,
                           description="hours from a case opening to its first public reply", aliases=("frt",)),
            pack_attribute(NAME, "escalation_level", "Escalation level", AttributeType.KEYWORD,
                           description="the support level a case is with: L1, L2 or L3"),
        ]

    def kinds(self, org_id: str, connector_name: str, connector_id: str) -> list[KindRule]:
        if connector_name in _HELP_DESKS:
            return [KindRule("support_case", record_types={"TICKET"})]
        if connector_name in _CRMS:
            return [KindRule("support_case", record_types={"CASE"})]
        return []

    def resolvers(self) -> Mapping[str, RelationshipResolver]:
        return {f"{NAME}.escalated_to": EscalatedTo()}

    def field_aliases(self) -> Mapping[str, str]:
        return {"urgency": "priority"}


def pack() -> SupportDeskPack:
    return SupportDeskPack()
