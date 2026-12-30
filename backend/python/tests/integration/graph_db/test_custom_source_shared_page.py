"""The citations of one shared chat page: a file a tool read live from Google Drive, and an item of a custom source.
Each reader is shown what they may read now: the file by its indexed copy, the item through the reader's own door.

The route the page asks, over each graph store. Environment: as in ``test_custom_source_graph_writes.py``.
"""
from __future__ import annotations

import asyncio
import contextvars
from types import SimpleNamespace
from typing import TYPE_CHECKING

import httpx
import pytest
from fastapi import FastAPI

from app.api.routes.record_access import router
from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import Connectors
from app.connectors.sources.custom_source import graph_writes as gw
from app.connectors.sources.custom_source.model import AccessWrite
from tests.integration.graph_db.test_custom_source_doors import (
    d,  # noqa: F401 - the fixture
)
from tests.integration.graph_db.test_custom_source_graph_writes import World
from tests.integration.graph_db.test_custom_source_writer import STORED, box, doc
from tests.support.bound_org import bound_like_auth

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

    from tests.integration.graph_db.test_custom_source_doors import Doored

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


class _SignedIn:
    def __init__(self, app: ASGIApp, user: dict[str, str]) -> None:
        self.app, self.user = app, user

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope.setdefault("state", {})["user"] = self.user
        with bound_like_auth(self.user):
            await self.app(scope, receive, send)


async def _shown(d: Doored, name: str, references: list[dict]) -> list[str]:  # noqa: F811
    """What the page says of each citation to this reader, in order."""
    async def graph_provider() -> object:
        return d.provider

    app = FastAPI()
    app.include_router(router)
    app.container = SimpleNamespace(graph_provider=graph_provider)
    transport = httpx.ASGITransport(app=_SignedIn(app, {"userId": d.uid(name), "orgId": d.org}))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # A request comes with no org bound; the app binds the one of its token.
        answer = await asyncio.create_task(
            client.post("/records/access", json={"references": references}), context=contextvars.Context())
    assert answer.status_code == 200, answer.text
    decided = answer.json()["decisions"]
    assert [x["source"] for x in decided] == references
    return [x["status"] for x in decided]


async def _drive_file(d: Doored, key: str, *readers: str) -> dict:  # noqa: F811
    """A Drive file with an indexed copy these people may read, cited as a tool that read it live does."""
    await d.provider.batch_update_nodes(
        [{"_key": d.other_conn, "id": d.other_conn, "type": Connectors.GOOGLE_DRIVE.value, "appGroup": "Google Workspace"}],
        C.APPS.value)
    await d.provider.batch_create_edges(
        [{"from_id": user, "from_collection": C.USERS.value, "to_id": d.other_conn, "to_collection": C.APPS.value,
          "syncState": "COMPLETED", "lastSyncUpdate": 1, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
         for user, _ in d.people.values()], C.USER_APP_RELATION.value)
    # (``Source.record`` reads a stored record, so the record is built with the plain builder of ``World``.)
    record = World.record(d, key, conn=d.other_conn)
    record.connector_name = Connectors.GOOGLE_DRIVE

    async def work(tx: gw.GraphTransactionStore) -> None:
        await gw.put_item(tx, record, container_id=None, parent_id=None)
        await gw.replace_access(
            tx, gw.Node(d.org, d.other_conn, "item", key), AccessWrite("none", "any"),
            holders=[World.user(d, n) for n in readers], above_id=None)

    await d.write(work)
    return {"kind": "live", "connector": Connectors.GOOGLE_DRIVE.value, "externalRecordId": record.external_record_id}


async def test_a_page_shows_a_live_file_and_hides_the_item_from_a_reader_whose_door_is_closed(d: Doored) -> None:  # noqa: F811
    assert await d.push(box(), doc("doc", "ann", "bob")) == [STORED, STORED]
    await d.settle("ann", "bob")
    page = [await _drive_file(d, f"drive-{d.conn}", "ann", "bob"), {"kind": "indexed", "recordId": d.id("item", "doc")}]
    assert await _shown(d, "ann", page) == ["readable", "readable"]

    await d.provider.close_push_doors(d.org, [d.uid("ann")])

    assert await _shown(d, "ann", page) == ["readable", "denied"]
    assert await _shown(d, "bob", page) == ["readable", "readable"]
    assert await _shown(d, "cat", page) == ["denied", "denied"], "given neither"
