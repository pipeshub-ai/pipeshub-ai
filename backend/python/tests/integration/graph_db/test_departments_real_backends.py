"""The shared department seed on a real Neo4j and a real ArangoDB, where ``ensure_schema`` already wrote the global departments:
seeding again for an org writes no second node of a name, links the org to each once, and the relink is not a step of these stores.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && pytest tests/integration/graph_db/test_departments_real_backends.py -m integration
"""
from __future__ import annotations

from collections import Counter
from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames, DepartmentNames
from app.services.graph_db.departments import ensure_org_departments
from tests.integration.graph_db.test_record_organizations_real_backends import (
    ORGS,
    backend,  # noqa: F401 - the fixture
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
_DEPTS, _LINKS = CollectionNames.DEPARTMENTS.value, CollectionNames.ORG_DEPARTMENT_RELATION.value


async def _global_names(provider: Any) -> Counter:  # noqa: ANN401
    return Counter(d["departmentName"] for d in await provider.get_nodes_by_filters(_DEPTS, {"orgId": None}, raise_on_error=True))


async def test_seeding_for_an_org_adds_no_second_global_department_and_links_each_once(backend) -> None:  # noqa: F811
    provider, org = backend
    await provider.ensure_schema()
    before = await _global_names(provider)
    assert set(before) >= {d.value for d in DepartmentNames}
    await provider.batch_upsert_nodes([{"id": org, "accountType": "individual", "isActive": True}], ORGS)
    try:
        assert await ensure_org_departments(provider, org) == 0
        assert await ensure_org_departments(provider, org) == 0

        assert await _global_names(provider) == before
        links = await provider.get_edges_from_node(f"{ORGS}/{org}", _LINKS, raise_on_error=True)
        targets = Counter(e.get("_to") or e.get("to_id") for e in links)
        assert len(targets) == sum(before.values()) and set(targets.values()) == {1}
        with pytest.raises(NotImplementedError):
            await provider.relink_classified_departments(org)
    finally:
        links = await provider.get_edges_from_node(f"{ORGS}/{org}", _LINKS)
        await provider.batch_delete_edges([
            {"from_id": org, "from_collection": ORGS, "to_id": (e.get("_to") or e.get("to_id")).split("/")[-1], "to_collection": _DEPTS}
            for e in links
        ], _LINKS)
