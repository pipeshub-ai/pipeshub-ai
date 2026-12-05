"""The context read probes only the kind of node its parent_type names: the same key on a node of another kind, or of another org, gives
no role (both graph engines).

ArangoDB keys are per collection, and a Neo4j id is per label, so ``apps/x`` of one org and ``records/x`` of another may exist together. The
fallback of the read (a node with no path to it reads as READER) must not let the org-A record vouch for the org-B app of the same key.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .fixture_graph import ORG, app, rec, rg
from .org_scope_support import A_OK, ORG_B, UA, P, world
from .test_kh_root_one_row_per_app import _Arango, _Neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

K_APP, K_RG, K_REC = f"{P}coll-app", f"{P}coll-rg", f"{P}coll-rec"
NO_CAPABILITY = ("canUpload", "canCreateFolders", "canEdit", "canDelete", "canManagePermissions")


def _world() -> tuple[list[dict], list[dict]]:
    nodes, edges = world()
    nodes += [
        app(K_APP, K_APP, connector="ONEDRIVE", app_group="OneDrive", orgId=ORG_B), rec(K_APP, "r", connector_id=A_OK),          # org B app, org A record
        rg(K_RG, K_RG, group_type="DRIVE", connector="ONEDRIVE", connectorId=A_OK, orgId=ORG_B), rec(K_RG, "r", connector_id=A_OK),  # org B group, org A record
        rec(K_REC, "r", connector_id=A_OK, orgId=ORG_B), app(K_REC, K_REC, connector="ONEDRIVE", app_group="OneDrive", orgId=ORG),  # org B record, org A app
    ]
    return nodes, edges


@pytest.fixture(params=["neo4j", "arango"])
async def be(request, neo4j_provider, neo4j_settings, arango_provider, arango_settings) -> AsyncIterator:
    store = _Arango(arango_provider, arango_settings) if request.param == "arango" else _Neo4j(neo4j_provider, neo4j_settings)
    store.name = request.param
    await store.drop()
    await store.load(*_world())
    yield store
    await store.drop()


@pytest.mark.parametrize(("key", "parent_type"), [(K_APP, "app"), (K_RG, "recordGroup"), (K_REC, "record"), (K_REC, "folder")],
                         ids=["app", "record_group", "record", "folder"])
async def test_a_node_of_another_org_gives_no_role_whatever_node_of_this_org_shares_its_key(be, key: str, parent_type: str) -> None:
    ctx = await be.provider.get_knowledge_hub_context_permissions(UA, ORG, key, parent_type=parent_type)
    assert ctx["role"] is None and not any(ctx[k] for k in NO_CAPABILITY), ctx


@pytest.mark.parametrize(("key", "parent_type"), [(K_APP, "record"), (K_RG, "record"), (K_REC, "app")], ids=["app_key_as_record", "group_key_as_record", "record_key_as_app"])
async def test_a_node_of_this_org_reads_as_reader_with_no_capability_when_it_has_no_path(be, key: str, parent_type: str) -> None:
    """Unchanged: the node the parent_type names is of the request's org and no path reaches it."""
    ctx = await be.provider.get_knowledge_hub_context_permissions(UA, ORG, key, parent_type=parent_type)
    assert ctx["role"] == "READER" and not any(ctx[k] for k in NO_CAPABILITY), ctx
