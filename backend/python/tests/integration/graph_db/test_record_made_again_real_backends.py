"""A record made again under its key starts with the access its source gives it now (``record_made_again_support``): Neo4j, ArangoDB.
The PostgreSQL twin is ``postgres/test_record_made_again_pg.py``.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from tests.integration.graph_db import record_made_again_support as scenario
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(180)]


@pytest.fixture
async def arango() -> AsyncIterator[Any]:
    try:
        provider = await connect_arango(scenario.logger, "grant_writers_it")
    except Exception as exc:
        backend_unavailable("arango", exc)
    yield provider
    await provider.disconnect()


@pytest.fixture
async def neo4j(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    try:
        provider = await connect_neo4j(scenario.logger, monkeypatch)
    except Exception as exc:
        backend_unavailable("neo4j", exc)
    yield provider
    await provider.disconnect()


def _drop(arango: Any) -> Callable[[list[str]], Awaitable[object]]:  # noqa: ANN401
    async def drop(keys: list[str]) -> None:      # the records only: their edges stay behind
        await arango.http_client.execute_aql("FOR d IN records FILTER d._key IN @keys REMOVE d IN records", {"keys": keys})
    return drop


def _drop_neo4j(neo4j: Any) -> Callable[[list[str]], Awaitable[object]]:  # noqa: ANN401
    async def drop(keys: list[str]) -> None:      # their relationships go with them
        await neo4j.delete_nodes(keys, scenario.R)
    return drop


@pytest.mark.parametrize("path", scenario.PATHS)
@pytest.mark.parametrize("source", scenario.SOURCES)
@pytest.mark.parametrize("kind", scenario.KINDS)
async def test_only_the_listed_person_opens_it_arango(arango: Any, kind: str, source: str, path: str) -> None:  # noqa: ANN401
    await scenario.only_the_listed_person_opens_it(arango, _drop(arango), kind, source, path)


async def test_deleted_after_the_slice_was_read_arango(arango: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
    await scenario.deleted_after_the_slice_was_read(arango, _drop(arango), monkeypatch)


@pytest.mark.parametrize("path", scenario.PATHS)
@pytest.mark.parametrize("kind", scenario.KINDS)
async def test_only_the_listed_person_opens_it_neo4j(neo4j: Any, kind: str, path: str) -> None:  # noqa: ANN401
    await scenario.only_the_listed_person_opens_it(neo4j, _drop_neo4j(neo4j), kind, "left", path)


@pytest.mark.parametrize("path", scenario.FAILS)
async def test_a_failed_clear_writes_nothing_arango(arango: Any, monkeypatch: pytest.MonkeyPatch, path: str) -> None:  # noqa: ANN401
    await scenario.a_failed_clear_writes_nothing(arango, _drop(arango), monkeypatch, path)


@pytest.mark.parametrize("back", scenario.BACKS)
async def test_a_parent_made_again_lends_nothing_yet_arango(arango: Any, back: str) -> None:  # noqa: ANN401
    await scenario.a_parent_made_again_lends_nothing_yet(arango, _drop(arango), back)


@pytest.mark.parametrize("back", scenario.BACKS)
async def test_a_parent_made_again_lends_nothing_yet_neo4j(neo4j: Any, back: str) -> None:  # noqa: ANN401
    await scenario.a_parent_made_again_lends_nothing_yet(neo4j, _drop_neo4j(neo4j), back)


@pytest.mark.parametrize("first", ["parent", "child"])
async def test_a_child_and_its_parent_made_again_arango(arango: Any, first: str) -> None:  # noqa: ANN401
    await scenario.both_made_again(arango, _drop(arango), first)


@pytest.mark.parametrize("first", ["parent", "child"])
async def test_a_child_and_its_parent_made_again_neo4j(neo4j: Any, first: str) -> None:  # noqa: ANN401
    await scenario.both_made_again(neo4j, _drop_neo4j(neo4j), first)


async def test_a_grant_written_meanwhile_stays_arango(arango: Any) -> None:  # noqa: ANN401
    await scenario.a_grant_written_meanwhile_stays(arango, _drop(arango), None)


async def test_rightful_access_stays_arango(arango: Any) -> None:  # noqa: ANN401
    await scenario.rightful_access_stays(arango)


async def test_rightful_access_stays_neo4j(neo4j: Any) -> None:  # noqa: ANN401
    await scenario.rightful_access_stays(neo4j)


@pytest.mark.parametrize("hold", scenario.HOLDS)
async def test_two_syncs_create_them_at_once_arango(arango: Any, monkeypatch: pytest.MonkeyPatch, hold: str) -> None:  # noqa: ANN401
    await scenario.two_syncs_create_them_at_once(arango, monkeypatch, hold)
