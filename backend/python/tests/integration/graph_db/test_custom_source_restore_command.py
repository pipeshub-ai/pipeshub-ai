"""``restore mark`` and ``restore open`` as an operator runs them, on the container, store and processor this build wires: every
organisation's sources close, each with its own organisation bound, and one opens again only by its own name.
"""
from __future__ import annotations

import asyncio
import contextvars
import os
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from app import edition_services
from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.service import config_node_constants
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.registry.connector_registry import _org_app_edge
from app.connectors.sources.custom_source import restore
from app.connectors.sources.custom_source.model import UNSET
from app.core.org_context import bound_org_id, for_org
from app.edition_config import build_graph_data_store
from tests.integration.graph_db.test_custom_source_graph_writes import (
    ARANGO_DB,
    _connect,
    _disconnect,
    logger,
)
from tests.integration.graph_db.test_custom_source_writer import (
    CLIENT,
    Source,
    as_indexed,
    box,
    doc,
)
from tests.integration.real_graph import ARANGO_PASSWORD

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

PROVIDERS = {"neo4j": "Neo4jProvider", "arango": "ArangoHTTPProvider", "postgres": "PostgresGraphProvider"}
ENTRIES = (box("box"), doc("doc", "ann"))


class Organisation(Source):
    """One organisation with one custom source, whose item ann reads."""

    async def seed(self) -> None:
        with for_org(self.org, job="restore-test"):
            await super().seed()
            await self.set_source(type="Custom Source")
            await self.provider.batch_create_edges([_org_app_edge(self.org, self.conn, 1)], C.ORG_APP_RELATION.value)
            await self.open_doors()
            await self.push()
            await as_indexed(self, "doc", f"v-{self.conn}")

    async def push(self, *left_out: str) -> None:
        """The entries, without the places named in ``left_out``."""
        entries = [replace(e, **dict.fromkeys(left_out, UNSET)) for e in ENTRIES]
        with for_org(self.org, job="restore-test"):
            outcomes = await self.writer.apply(self.ctx, entries)
            assert not [o.error for o in outcomes if o.error]

    async def found_by_ann(self) -> bool:
        """By opening the item or by a search; both must agree."""
        with for_org(self.org, job="restore-test"):
            key, user_id = self.people["ann"]
            node = self.id("item", "doc")
            opened = node in (await self.provider.check_access(key, self.org, node_ids=[node])).node_ids
            searched = node in (await self.provider.get_accessible_virtual_record_ids(user_id, self.org, raise_on_error=True)).values()
            assert opened == searched, f"{opened=} {searched=}"
            return opened

    async def app(self) -> dict:
        with for_org(self.org, job="restore-test"):
            return await self.provider.get_document(self.conn, C.APPS.value, raise_on_error=True)

    async def clean(self) -> None:
        with for_org(self.org, job="restore-test"):
            await super().clean()


class Restored:
    def __init__(self, store: str, a: Organisation, b: Organisation) -> None:
        self.store, self.a, self.b = store, a, b
        #: What wrote each limit: the classes, the org of the processor, of its store and of the context.
        self.wrote: list[tuple] = []

    async def run(self, *argv: str) -> int:
        """The command; its process has no organisation bound."""
        return await asyncio.create_task(restore._main(list(argv)), context=contextvars.Context())


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def r(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Restored]:
    provider = await _connect(request.param, monkeypatch)
    if request.param == "arango":
        from app.services.graph_db.arango.ingest_rows import ArangoIngestRows

        await ArangoIngestRows(provider).ensure_schema()
    found = Restored(request.param, Organisation(provider), Organisation(provider))
    ours = {found.a.org, found.b.org}

    # The settings store of the command, without a server.
    settings = InMemoryKeyValueStore(logger)
    monkeypatch.setenv("SECRET_KEY", "restore-command-test-secret-0123456789")
    monkeypatch.setattr(EncryptedKeyValueStore, "_create_store", lambda *_: settings)
    monkeypatch.setenv("DATA_STORE", {"arango": "arangodb"}.get(request.param, request.param))
    if request.param == "arango":
        await ConfigurationService(logger, EncryptedKeyValueStore(logger)).set_config(config_node_constants.ARANGODB.value, {
            "url": os.environ["ARANGO_IT_URL"], "username": "root", "password": ARANGO_PASSWORD, "db": ARANGO_DB})

    # The command closes the sources of every organisation in the store; other tests keep theirs.
    provider_class = getattr(edition_services, PROVIDERS[request.param])
    every_org = provider_class.get_all_orgs

    async def our_orgs(self: Any, *args: Any, **kwargs: Any) -> list[dict]:  # noqa: ANN401
        return [o for o in await every_org(self, *args, **kwargs) if (o.get("_key") or o.get("id")) in ours]

    monkeypatch.setattr(provider_class, "get_all_orgs", our_orgs)
    close = DataSourceEntitiesProcessor.close_for_resync

    async def noted(self: Any, connector_id: str, *args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        store = self.data_store_provider
        found.wrote.append((type(self), type(store), type(store.graph_provider), connector_id, self.org_id,
                            getattr(store, "org_id", self.org_id), bound_org_id()))
        return await close(self, connector_id, *args, **kwargs)

    monkeypatch.setattr(DataSourceEntitiesProcessor, "close_for_resync", noted)
    try:
        for org in (found.a, found.b):
            await org.seed()
            assert await org.found_by_ann()
        yield found
    finally:
        try:
            for org in (found.a, found.b):
                await org.clean()
        finally:
            await _disconnect(provider)


async def test_mark_closes_the_sources_of_every_organisation_as_the_service_would(r: Restored) -> None:
    assert await r.run("mark") == 0

    classes = (edition_services.get_data_entities_processor_cls(), type(build_graph_data_store(logger, r.a.provider, None)),
               getattr(edition_services, PROVIDERS[r.store]))
    assert sorted(r.wrote, key=str) == sorted(((*classes, o.conn, o.org, o.org, o.org) for o in (r.a, r.b)), key=str)
    for org in (r.a, r.b):
        assert not await org.found_by_ann()
        app = await org.app()
        assert app["resyncRequired"] and app["restoreId"] and not app["ingestCredentials"]
    assert (await r.a.app())["restoreId"] != (await r.b.app())["restoreId"]


@pytest.mark.parametrize("left_out", [(), ("parent",)], ids=["places-named", "no-parent-left-out"])
async def test_open_opens_only_the_source_and_organisation_it_names(
    r: Restored, capsys: pytest.CaptureFixture, left_out: tuple[str, ...],
) -> None:
    assert await r.run("mark") == 0
    assert await r.run("open", "--org", r.a.org, "--source", r.a.conn) == 1, "nothing was sent again yet"
    for org in (r.a, r.b):
        with for_org(org.org, job="restore-test"):
            await org.set_source(ingestCredentials=[CLIENT])
        await org.push(*left_out)

    capsys.readouterr()
    assert await r.run("open", "--org", r.a.org, "--source", r.b.conn) == 1, "another organisation's source"
    assert "There is no source here" in capsys.readouterr().err
    assert not await r.a.found_by_ann() and not await r.b.found_by_ann()

    assert await r.run("open", "--org", r.a.org, "--source", r.a.conn) == 0
    assert await r.a.found_by_ann()
    assert not await r.b.found_by_ann()


async def test_open_names_an_entry_whose_stored_place_was_left_out(r: Restored, capsys: pytest.CaptureFixture) -> None:
    assert await r.run("mark") == 0
    with for_org(r.a.org, job="restore-test"):
        await r.a.set_source(ingestCredentials=[CLIENT])
    await r.a.push("container")  # the item lies in a container; the container itself has no such place

    capsys.readouterr()
    assert await r.run("open", "--org", r.a.org, "--source", r.a.conn) == 1
    said = capsys.readouterr().err
    assert "1 entry has not been sent again" in said and "item 'doc'" in said and "container 'box'" not in said
    assert not await r.a.found_by_ann()

    await r.a.push()
    assert await r.run("open", "--org", r.a.org, "--source", r.a.conn) == 0


async def test_an_organisation_that_fails_is_named_and_stays_closed(
    r: Restored, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture,
) -> None:
    close, down = DataSourceEntitiesProcessor.close_for_resync, {r.a.conn}

    async def refusing(self: Any, connector_id: str, marks: dict, **kwargs: Any) -> bool:  # noqa: ANN401
        if connector_id in down and "resyncRequired" in marks:
            raise ConnectionError("the store did not answer")
        return await close(self, connector_id, marks, **kwargs)

    monkeypatch.setattr(DataSourceEntitiesProcessor, "close_for_resync", refusing)
    assert await r.run("mark") == 1
    said = capsys.readouterr().err
    assert f"{r.a.org}/{r.a.conn}" in said and r.b.org not in said
    assert not await r.a.found_by_ann() and not await r.b.found_by_ann()

    down.clear()
    assert await r.run("mark") == 0
    assert (await r.a.app())["resyncRequired"]
    assert not await r.a.found_by_ann() and not await r.b.found_by_ann()
