"""The demo sync stops before it writes what it cannot know, and keeps slow work off the event loop."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from app.connectors.sources.demo import connector as demo_connector
from app.connectors.sources.demo.accounts import sync_accounts
from app.connectors.sources.demo.fixture_loader import FixtureError, load_fixture

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

ORG_ID = "org-demo"


class _Graph:
    """A provider whose organisation read fails, answering ``[]`` unless asked to raise, as the real ones do."""

    def __init__(self) -> None:
        self.upserted: list[dict] = []

    async def get_all_orgs(self, is_external: bool = False, *, raise_on_error: bool = False) -> list[dict]:
        if raise_on_error:
            raise ConnectionError("graph down")
        return []

    async def batch_upsert_orgs(self, orgs: list[dict]) -> None:
        self.upserted.extend(orgs)

    async def batch_create_edges(self, edges: list[dict], collection: str) -> None:
        return None

    async def delete_edges_from(self, *args: Any) -> None:  # noqa: ANN401
        return None

    async def delete_edges_to(self, **kwargs: Any) -> None:  # noqa: ANN401
        return None


class _Store:
    def __init__(self) -> None:
        self.graph = _Graph()

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[_Graph]:
        yield self.graph


async def test_a_failed_read_of_the_existing_organisations_writes_no_second_organisation() -> None:
    store = _Store()
    group = SimpleNamespace(id="rg-vandelay")
    with pytest.raises(ConnectionError):
        await sync_accounts(store, ORG_ID, [(group, {"id": "vandelay", "name": "Vandelay Industries"})], 1)
    assert store.graph.upserted == []


async def test_opening_a_full_company_record_with_the_option_off_loads_it_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    on_loop: list[bool] = []
    real = demo_connector.load_fixture

    def watched(*args: Any, **kwargs: Any) -> dict:  # noqa: ANN401
        on_loop.append(threading.current_thread() is threading.main_thread())
        return real(*args, **kwargs)

    connector = demo_connector.DemoConnector(
        logging.getLogger("demo-guards"), MagicMock(), MagicMock(), MagicMock(), "demo-1",
    )
    await connector._load_fixture()
    default_ids = set(demo_connector.render_bodies(load_fixture()))
    volume_only = next(i for i in demo_connector.render_bodies(load_fixture(volume=True)) if i not in default_ids)
    monkeypatch.setattr(demo_connector, "load_fixture", watched)

    response = await connector.stream_record(SimpleNamespace(external_record_id=volume_only))

    assert b"".join([chunk async for chunk in response.body_iterator])
    assert on_loop == [False]


async def test_a_relation_type_the_graph_does_not_have_fails_loading_before_the_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    fx = load_fixture()
    fx["records"][0]["relations"] = [{"type": "RELTAED", "to": fx["records"][1]["id"]}]
    monkeypatch.setattr(demo_connector, "load_fixture", lambda **_: fx)
    connector = demo_connector.DemoConnector(
        logging.getLogger("demo-guards"), MagicMock(), MagicMock(), MagicMock(), "demo-1",
    )
    with pytest.raises(FixtureError, match="RELTAED"):
        await connector._load_fixture()
    assert connector._fixture is None


@pytest.mark.parametrize("volume", [False, True], ids=["default", "full_company"])
async def test_loading_the_company_reads_and_renders_it_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, volume: bool,
) -> None:
    on_loop: list[bool] = []
    real_load, real_render = demo_connector.load_fixture, demo_connector.render_bodies

    def watched_load(*args: Any, **kwargs: Any) -> dict:  # noqa: ANN401
        on_loop.append(threading.current_thread() is threading.main_thread())
        return real_load(*args, **kwargs)

    def watched_render(*args: Any, **kwargs: Any) -> dict:  # noqa: ANN401
        on_loop.append(threading.current_thread() is threading.main_thread())
        return real_render(*args, **kwargs)

    monkeypatch.setattr(demo_connector, "load_fixture", watched_load)
    monkeypatch.setattr(demo_connector, "render_bodies", watched_render)
    connector = demo_connector.DemoConnector(
        logging.getLogger("demo-guards"), MagicMock(), MagicMock(), MagicMock(), "demo-1",
    )
    connector._volume = volume

    fx = await connector._load_fixture()

    assert on_loop == [False, False]
    assert fx["records"] and connector._bodies


async def test_a_load_that_finishes_after_the_option_changed_does_not_replace_the_current_company(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release_default = threading.Event()
    real = demo_connector._read_fixture

    def gated(*, volume: bool) -> tuple[dict, dict]:
        if not volume:
            release_default.wait(timeout=30)
        return real(volume=volume)

    monkeypatch.setattr(demo_connector, "_read_fixture", gated)
    connector = demo_connector.DemoConnector(
        logging.getLogger("demo-guards"), MagicMock(), MagicMock(), MagicMock(), "demo-1",
    )
    stale = asyncio.ensure_future(connector._load_fixture())
    await asyncio.sleep(0)
    # The full company option is switched on while the default load is still running.
    connector._volume, connector._fixture = True, None
    full = await connector._load_fixture()
    release_default.set()
    await stale

    assert connector._fixture is full
    full_ids = set(demo_connector.render_bodies(full))
    assert set(connector._bodies) == full_ids
    assert len(full_ids) > len(demo_connector.render_bodies(load_fixture()))
