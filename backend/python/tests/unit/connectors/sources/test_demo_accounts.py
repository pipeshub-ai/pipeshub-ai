"""The demo's CRM accounts write only organisations the demo owns.

An organisation node has no field that says who wrote it, so a same-named organisation another
connector wrote (a Salesforce connector's account) used to be matched by name, rewritten whole
and stripped of its prospect edges. The demo now rewrites only the node under its own key, or one
that entity extraction made, and gives every other account an organisation of its own.
"""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from app.connectors.sources.demo.accounts import owned_key, sync_accounts
from app.modules.entity_resolution.organizations import extracted_organization_id

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

ORG_ID = "org-1"
CONNECTOR = "demo-1"
GLOBEX = {"id": "globex", "name": "Globex Corporation", "domain": "globex.example"}
GROUP = SimpleNamespace(id="rg-globex")


class _Graph:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.upserted: list[dict] = []
        self.edges_deleted_to: list[str] = []
        self.edges_deleted_from: list[str] = []

    async def get_all_orgs(self, is_external: bool = False, *, raise_on_error: bool = False) -> list[dict]:
        return self.rows

    async def batch_upsert_orgs(self, orgs: list[dict]) -> None:
        self.upserted.extend(orgs)

    async def batch_create_edges(self, edges: list[dict], collection: str) -> None:
        return None

    async def delete_edges_from(self, group_id: str, *_args: Any) -> None:  # noqa: ANN401
        self.edges_deleted_from.append(group_id)

    async def delete_edges_to(self, **kwargs: Any) -> None:  # noqa: ANN401
        self.edges_deleted_to.append(kwargs["to_id"])


class _Store:
    def __init__(self, rows: list[dict]) -> None:
        self.graph = _Graph(rows)

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[_Graph]:
        yield self.graph


def _row(key: str, name: str = GLOBEX["name"], **fields: Any) -> dict:  # noqa: ANN401
    return {"_key": key, "name": name, "isExternal": True, "parentOrgId": ORG_ID, **fields}


async def _sync(rows: list[dict]) -> tuple[_Store, dict[str, str]]:
    store = _Store(rows)
    return store, await sync_accounts(store, ORG_ID, CONNECTOR, [(GROUP, GLOBEX)], 1)


async def test_an_organisation_another_connector_wrote_is_left_alone_and_the_account_gets_its_own() -> None:
    real = _row("real-globex", website="https://globex.example", industry="Energy", phone="555-0100")
    store, keys = await _sync([real])

    assert keys["globex"] == owned_key(CONNECTOR, "globex") != "real-globex"
    assert [org["_key"] for org in store.graph.upserted] == [owned_key(CONNECTOR, "globex")]
    # Its prospect edges are the other connector's: none is removed.
    assert store.graph.edges_deleted_to == []
    assert real["industry"] == "Energy"


async def test_the_organisation_this_connector_wrote_is_updated_in_place_on_a_resync() -> None:
    mine = owned_key(CONNECTOR, "globex")
    store, keys = await _sync([_row(mine, "Globex Corp (old name)")])

    assert keys["globex"] == mine
    assert [org["_key"] for org in store.graph.upserted] == [mine]
    assert store.graph.edges_deleted_to == [mine]
    assert store.graph.edges_deleted_from == [GROUP.id]


async def test_two_connector_instances_do_not_share_an_organisation() -> None:
    other_instance = owned_key("demo-2", "globex")
    store, keys = await _sync([_row(other_instance)])

    assert keys["globex"] == owned_key(CONNECTOR, "globex") != other_instance
    assert store.graph.edges_deleted_to == []


async def test_an_organisation_extraction_made_from_documents_is_taken_over() -> None:
    extracted = extracted_organization_id(ORG_ID, GLOBEX["name"])
    store, keys = await _sync([_row(extracted)])

    assert keys["globex"] == extracted
    assert [org["_key"] for org in store.graph.upserted] == [extracted]


async def test_an_organisation_of_another_org_is_never_matched() -> None:
    store, keys = await _sync([_row("globex-of-org-2", parentOrgId="org-2")])

    assert keys["globex"] == owned_key(CONNECTOR, "globex")
    assert store.graph.edges_deleted_to == []
