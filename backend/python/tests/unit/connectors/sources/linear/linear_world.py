"""The Linear connector whole, in one process: the connector, its data source and GraphQL documents and the entities
processor are the real ones, over a Linear workspace in memory (``linear_workspace``) and a store that keeps trashed
records (``trash_store``). ``index`` stands in for the indexing service: a record is read again from Linear only when an
event asks for it, so ``indexed`` holds what search serves.
"""

from __future__ import annotations

import logging
import re
import types
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.connectors.sources.linear import connector as connector_module
from app.connectors.sources.linear.connector import LinearConnector
from app.sources.client.graphql.client import GraphQLClient
from app.sources.external.linear import linear as datasource_module
from tests.integration.graph_db.linear_workspace import LinearWorkspace
from tests.support.trash_store import TrashWorld

if TYPE_CHECKING:
    import pytest

    from app.sources.client.graphql.response import GraphQLResponse

MINUTE = 60_000
DAY = 24 * 60 * MINUTE


class _Config:
    def __init__(self, connector_id: str, config: dict[str, Any]) -> None:
        self.path, self.config = f"/services/connectors/{connector_id}/config", config
        self.values: dict[str, object] = {}

    async def get_config(self, path: str, default: object = None, **_: object) -> object:
        return self.config if path == self.path else self.values.get(path, default)

    async def create_config_if_absent(self, path: str, value: object, **_: object) -> bool:
        return self.values.setdefault(path, value) is value

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return [k for k in self.values if k.startswith(directory)]


class LinearWorld:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, connector_id: str = "linear-1") -> None:
        self.ws = ws = LinearWorkspace()
        self.trash = TrashWorld(connector_id)
        self.me, self.alice = ws.user("Sync"), ws.user("Alice")
        ws.sync_user = self.me
        for person in ws.users:
            self.trash.add_user(person.email)
        self.team = ws.team("ENG", members=[self.me, self.alice])
        self.filters: dict[str, Any] = {}
        self.indexed: dict[str, str] = {}

        async def execute(_client: object, query: str, variables: dict[str, Any] | None = None, **_: object) -> GraphQLResponse:
            return await ws.execute(query, variables)

        monkeypatch.setattr(GraphQLClient, "execute", execute)
        transport = ws.http()
        shim = types.SimpleNamespace(**{n: getattr(httpx, n) for n in dir(httpx) if not n.startswith("__")})
        shim.AsyncClient = lambda *a, **kw: httpx.AsyncClient(*a, **{**kw, "transport": transport})
        monkeypatch.setattr(datasource_module, "httpx", shim)
        monkeypatch.setattr(connector_module, "get_epoch_timestamp_in_ms", lambda: ws.now)

        self._config = _Config(connector_id, {
            "auth": {"authType": "API_TOKEN", "apiToken": ws.token}, "credentials": {},
            "filters": {"sync": {"values": self.filters}, "indexing": {"values": {}}}})
        self.restart()

    def restart(self) -> None:
        """The connector as a new process has it: what is stored is there, what the last one kept in memory is not."""
        self.connector = LinearConnector(
            logging.getLogger("linear-world"), self.trash.processor, self.trash.provider,
            self._config, self.trash.connector_id, "team", "it-admin")
        self.connector.notify = AsyncMock()
        self.connector._sleep = AsyncMock()

    async def sync(self, *, trouble: bool = False) -> None:
        """One sync, long after the last change: the connector reads a short overlap again, and what falls into it says
        nothing. ``trouble``: a step of it fails."""
        if self.connector.data_source is None:
            assert await self.connector.init() is True
        self.ws.operations.clear()
        self.connector.notify.reset_mock()
        self.ws.tick(10 * MINUTE)
        await self.connector.run_sync()
        self.ws.tick(10 * MINUTE)
        assert not self.ws.gaps, f"the fake Linear does not model {self.ws.gaps}"
        told = [call.kwargs.get("message") for call in self.connector.notify.await_args_list]
        assert bool(told) is trouble, told

    async def full_sync(self) -> None:
        """A full sync as the connector sees it: its checkpoints are gone, the records are not."""
        self.trash.graph.sync_points.clear()
        await self.sync()

    def calls(self, operation: str) -> int:
        """How often the last sync sent the operation."""
        return self.ws.operations.count(operation.lower())

    async def index(self) -> list[str]:
        """Index what was asked for since the last time; the external ids, once per event."""
        done = []
        for key, _ in self.trash.events:
            row = self.trash.graph.get_node(CollectionNames.RECORDS.value, key)
            record = await self.trash.processor.get_record_by_external_id(self.trash.connector_id, row["externalRecordId"])
            body = (await self.connector.stream_record(record)).body_iterator
            self.indexed[record.external_record_id] = b"".join(
                [c if isinstance(c, bytes) else c.encode() async for c in body]).decode()
            row.update(indexingStatus=ProgressStatus.COMPLETED.value)
            done.append(record.external_record_id)
        self.trash.events.clear()
        self.trash.written.clear()
        return done

    def revision(self, external_id: str) -> str:
        return self.trash.row(external_id)["externalRevisionId"]

    def stored_by_an_older_version(self) -> None:
        """The records as they were stored before their revision said what the text was made from."""
        for row in self.trash.graph.collections[CollectionNames.RECORDS.value].values():
            if row.get("externalRevisionId"):
                row["externalRevisionId"] = re.sub(r":c[=~][0-9a-f]{16}", "", row["externalRevisionId"])
