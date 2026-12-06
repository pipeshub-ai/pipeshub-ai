"""An IT-operations domain pack for tests of declared kinds.

Each rule shape the kind machinery serves appears once:

* ``runbook``: a WEBPAGE record anywhere, and a KB record group in ServiceNow
  only (another app's KB groups are no runbooks);
* ``incident``: a ticket whose item type is INCIDENT or PROBLEM;
* ``recording`` and ``dataset``: MEETING and SQL_TABLE records.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.modules.record_index import packs
from app.modules.record_index.pack_api import DOMAIN_PACK_CONTRACT_VERSION, KindRule

if TYPE_CHECKING:
    from collections.abc import Mapping

    import pytest

    from app.modules.record_index.pack_api import (
        AttributeDefinition,
        RelationshipResolver,
    )

OPS_KINDS = ("dataset", "incident", "recording", "runbook")
_EVERY_APP = (
    KindRule("runbook", record_types={"WEBPAGE"}),
    KindRule("incident", item_types={"INCIDENT", "PROBLEM"}),
    KindRule("recording", record_types={"MEETING"}),
    KindRule("dataset", record_types={"SQL_TABLE"}),
)
_KB_GROUP_APPS = frozenset({"SERVICENOW"})


class OpsHandbookPack:
    name = "test_ops_handbook"
    contract_version = DOMAIN_PACK_CONTRACT_VERSION

    def attributes(self, org_id: str) -> list[AttributeDefinition]:
        return []

    def kinds(self, org_id: str, connector_name: str, connector_id: str) -> list[KindRule]:
        rules = list(_EVERY_APP)
        if connector_name.upper() in _KB_GROUP_APPS:
            rules.append(KindRule("runbook", group_types={"KB"}))
        return rules

    def resolvers(self) -> Mapping[str, RelationshipResolver]:
        return {}


def use_ops_pack(monkeypatch: pytest.MonkeyPatch) -> OpsHandbookPack:
    """Register ``OpsHandbookPack`` as the only pack of the process for one test."""
    pack = OpsHandbookPack()
    registry = packs.PackRegistry()
    registry.register(pack)
    monkeypatch.setitem(packs._loaded, "packs", registry)
    return pack
