"""A record's content names the linked records its reader can open, on Neo4j and ArangoDB. PostgreSQL:
``tests/integration/graph_db/postgres/test_linked_items_in_content_pg.py``, with the same records and readers.

  li-app
    -> li-tickets   granted to ALL and NONE   -> li-ticket, li-inline (a file under the ticket's own access)
    -> li-files     granted to ALL            -> li-file

``li-foreign`` is a record of another organization, ``li-nowhere`` is no record.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.responses import Response

import app.edition_config  # noqa: F401  (binds the edition seams before the router loads)
from app.config.constants.arangodb import Connectors
from app.connectors.api.linked_items import with_openable_links
from app.connectors.api.router import _openable_by_caller
from app.models.entities import RecordType
from tests.integration.graph_permissions.fixture_graph import (
    ORG,
    _node,
    bt,
    nr,
    perm,
    rec,
    rg,
    user_app,
)
from tests.integration.graph_permissions.fixture_graph import app as app_node
from tests.integration.graph_permissions.loaders import (
    arango_shape,
    load_into_arango,
    load_into_neo4j,
)

pytestmark = pytest.mark.integration

APP, TICKET = "li-app", "li-ticket"
LINKED = {"li-inline": "Alpha photo", "li-file": "Beta contract", "li-foreign": "Delta foreign", "li-nowhere": "Gamma gone"}
READERS = {"li-all": {"li-inline", "li-file"}, "li-none": {"li-inline"}}
GROUPS = {"li-tickets": ("li-all", "li-none"), "li-files": ("li-all",)}
PLACE = {TICKET: "li-tickets", "li-inline": "li-tickets", "li-file": "li-files"}


async def content(provider: Any, user_id: str, org_id: str) -> str:  # noqa: ANN401
    """The ticket's content as this reader gets it."""
    links = [{"child_type": "record", "child_id": i, "child_name": name} for i, name in LINKED.items()]
    body = {"blocks": [], "block_groups": [{"index": 0, "type": "text_section", "data": "The ticket", "children_records": links}]}
    request = SimpleNamespace(state=SimpleNamespace(user={"userId": user_id, "orgId": org_id}))
    ticket = SimpleNamespace(id=TICKET, mime_type="application/blocks", connector_name=Connectors.GITHUB, record_type=RecordType.TICKET)
    out = await with_openable_links(
        Response(json.dumps(body), media_type="application/blocks"), ticket, _openable_by_caller(request, provider, user_id, org_id),
    )
    text = out.body.decode()
    assert "The ticket" in text
    return text


def named(text: str) -> set[str]:
    return {i for i, name in LINKED.items() if i in text or name in text}


def _graph() -> tuple[list, list]:
    group = {"group_type": "PROJECT", "connector": "GITHUB", "connectorId": APP, "permissionModel": "RECORD_GROUP_LEVEL"}
    nodes = [
        *(_node("User", u, userId=f"{u}-ext", email=f"{u}@example.com", fullName=u, isActive=True) for u in READERS),
        app_node(APP, "Tickets", connector="GITHUB", app_group="GitHub"),
        *(rg(g, g, **group) for g in GROUPS),
        *(rec(r, LINKED.get(r, r), connector_id=APP) for r in PLACE),
        rec("li-foreign", LINKED["li-foreign"], connector_id=APP, orgId="org-2"),
    ]
    edges = [
        *(user_app(u, APP) for u in READERS),
        *(nr(APP, g) for g in GROUPS),
        *(perm(u, g) for g, users in GROUPS.items() for u in users),
        *(e for r, g in PLACE.items() for e in (nr(g, r), bt(r, g))),
        *(perm(u, "li-foreign") for u in READERS),
    ]
    return nodes, edges


@pytest.fixture(scope="module")
async def graph(neo4j_provider, arango_provider, neo4j_settings, arango_settings) -> None:
    # The providers are asked for first: each empties its store when it is set up.
    nodes, edges = _graph()
    await load_into_neo4j(neo4j_settings, nodes, edges)
    await load_into_arango(arango_settings, *arango_shape(nodes, edges))


@pytest.fixture(params=["neo4j", "arango"])
def provider(request: pytest.FixtureRequest) -> object:
    return request.getfixturevalue(f"{request.param}_provider")


@pytest.mark.parametrize("user", READERS)
async def test_the_content_names_the_linked_records_this_reader_can_open(graph, provider, user: str) -> None:
    assert named(await content(provider, f"{user}-ext", ORG)) == READERS[user]


async def test_a_reader_of_another_organization_is_named_nothing(graph, provider) -> None:
    assert named(await content(provider, "li-all-ext", "org-2")) == set()
