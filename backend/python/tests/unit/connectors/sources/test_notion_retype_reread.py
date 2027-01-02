"""Notion: a property retyped in the source owes every row of its data source a read, stored before the catalog save;
the sync then lists those rows through Query a data source and clears the owe only after every row was written."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.connectors.sources.notion import connector as connector_module
from app.modules.attributes import catalog_store as cs
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.definition import AttributeType
from tests.unit.connectors.attributes import notion_world as world
from tests.unit.connectors.sources.test_notion_property_attributes import (
    CONNECTOR_ID,
    _connector,
    _key,
    _row_record,
    _search_answer,
    writing,  # noqa: F401
)

pytestmark = pytest.mark.asyncio

ORG = "org-1"
STAGE = _key(world.DS_DEALS, "St%3Ag")


def _retyped() -> list[dict[str, Any]]:
    """The deals' Stage turned from a number into a select in Notion."""
    sources = copy.deepcopy(world.DATA_SOURCES)
    sources[1]["properties"]["Stage"] = {"id": "St%3Ag", "name": "Stage", "type": "select",
                                         "select": {"options": [{"id": "o-won", "name": "Won", "color": "green"}]}}
    return sources


class _Floor:
    def __init__(self) -> None:
        self.value: int | None = None

    async def read(self) -> int | None:
        return self.value

    async def raise_to(self, count: int) -> None:
        self.value = max(self.value or 0, count)


class _Points:
    def __init__(self) -> None:
        self.data: dict[str, dict[str, Any]] = {}
        self.down = False

    async def read_sync_point(self, key: str) -> dict[str, Any]:
        return dict(self.data.get(key, {}))

    async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
        if self.down:
            raise ConnectionError("sync points down")
        self.data.setdefault(key, {}).update(data)


@pytest.fixture
def floor(monkeypatch: pytest.MonkeyPatch) -> _Floor:
    held = _Floor()
    monkeypatch.setattr(connector_module, "type_gen_floor", lambda *_a: held)
    return held


def _owed(connector: Any, points: _Points) -> list[str] | None:  # noqa: ANN401
    point = points.data.get(connector._reread_sync_point_key())
    return None if point is None else json.loads(point["dataSources"])


async def _registered(answers: list[Any]) -> tuple[Any, Any, _Points]:
    connector, config = _connector([_search_answer(world.DATA_SOURCES), *answers])
    connector.pages_sync_point = points = _Points()
    await connector._load_property_definitions()
    assert connector._property_read.read and _owed(connector, points) is None, "a first registration owes nothing"
    return connector, config, points


async def _stage_type(config: Any) -> AttributeType:  # noqa: ANN401
    return {d.key: d.type for d in await GenerationalCatalogStore(config).load_scope(ORG, CONNECTOR_ID)}[STAGE]


@pytest.mark.usefixtures("writing", "floor")
async def test_a_retype_owes_only_its_data_source_before_the_catalog_is_saved() -> None:
    connector, config, points = await _registered([_search_answer(_retyped())])
    gens: list[int] = []
    write = points.update_sync_point

    async def noting(key: str, data: dict[str, Any]) -> None:
        gens.append(await GenerationalCatalogStore(config).type_gen(ORG, CONNECTOR_ID))
        await write(key, data)

    before = await GenerationalCatalogStore(config).type_gen(ORG, CONNECTOR_ID)
    points.update_sync_point = noting  # type: ignore[method-assign]
    await connector._load_property_definitions()

    assert _owed(connector, points) == [world.DS_DEALS]
    assert gens == [before], "owed before the save published a new count"
    assert await _stage_type(config) is AttributeType.ENUM


@pytest.mark.usefixtures("writing", "floor")
async def test_a_failed_owe_saves_nothing() -> None:
    connector, config, points = await _registered([_search_answer(_retyped())])
    points.down = True
    await connector._load_property_definitions()
    assert not connector._property_read.read
    assert await _stage_type(config) is AttributeType.NUMBER, "the retype is seen again by the next run"


@pytest.mark.usefixtures("writing", "floor")
async def test_the_owe_survives_a_run_cut_off_between_it_and_the_save(monkeypatch: pytest.MonkeyPatch) -> None:
    connector, config, points = await _registered([_search_answer(_retyped())])

    async def cut_off(*_a: object, **_kw: object) -> None:
        raise ConnectionError("process stopped")

    monkeypatch.setattr(cs.GenerationalCatalogStore, "save_scope", cut_off)
    await connector._load_property_definitions()
    assert _owed(connector, points) == [world.DS_DEALS]
    assert await _stage_type(config) is AttributeType.NUMBER


def _added() -> list[dict[str, Any]]:
    """A property added to the deals in Notion: no row's last_edited_time need move."""
    sources = copy.deepcopy(world.DATA_SOURCES)
    sources[1]["properties"]["Won"] = {"id": "wn", "name": "Won", "type": "checkbox", "checkbox": {}}
    return sources


@pytest.mark.usefixtures("writing", "floor")
async def test_a_property_added_in_notion_owes_its_data_source_before_the_catalog_is_saved() -> None:
    connector, config, points = await _registered([_search_answer(_added())])
    gens: list[int] = []
    write = points.update_sync_point

    async def noting(key: str, data: dict[str, Any]) -> None:
        gens.append(await GenerationalCatalogStore(config).type_gen(ORG, CONNECTOR_ID))
        await write(key, data)

    before = await GenerationalCatalogStore(config).type_gen(ORG, CONNECTOR_ID)
    points.update_sync_point = noting  # type: ignore[method-assign]
    await connector._load_property_definitions()

    assert _owed(connector, points) == [world.DS_DEALS]
    assert gens == [before], "owed before the save published a new count"
    stored = {d.key for d in await GenerationalCatalogStore(config).load_scope(ORG, CONNECTOR_ID)}
    assert _key(world.DS_DEALS, "wn") in stored


@pytest.mark.usefixtures("writing", "floor")
async def test_a_failed_owe_of_an_added_property_saves_nothing() -> None:
    connector, config, points = await _registered([_search_answer(_added())])
    points.down = True
    await connector._load_property_definitions()
    assert not connector._property_read.read
    stored = {d.key for d in await GenerationalCatalogStore(config).load_scope(ORG, CONNECTOR_ID)}
    assert _key(world.DS_DEALS, "wn") not in stored, "the new property is seen again by the next run"


def _query_answer(rows: list[dict[str, Any]], *, more: str | None = None) -> SimpleNamespace:
    body = {"object": "list", "results": rows, "has_more": more is not None, "next_cursor": more}
    return SimpleNamespace(success=True, status_code=200, error=None, data=SimpleNamespace(json=lambda: body))


ANSWERED_EDIT = "2023-11-14T22:13:00.000Z"
DEAL_ROW = {**copy.deepcopy(world.ROWS[3]), "last_edited_time": ANSWERED_EDIT}
SECOND_DEAL = {**copy.deepcopy(DEAL_ROW), "id": "row-deal-2"}


@pytest.mark.usefixtures("writing", "floor")
async def test_the_sync_reads_every_row_of_an_owed_data_source_and_clears_it_only_after() -> None:
    connector, _, points = await _registered([])
    await points.update_sync_point(connector._reread_sync_point_key(), {"dataSources": json.dumps([world.DS_DEALS])})
    datasource = connector._get_fresh_datasource.return_value
    datasource.query_data_source_by_id = AsyncMock(side_effect=[
        _query_answer([DEAL_ROW], more="c2"), _query_answer([SECOND_DEAL])])
    stored = {p["id"]: _row_record(p) for p in (DEAL_ROW, SECOND_DEAL)}
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(
        side_effect=lambda _cid, external_id: stored.get(external_id))
    write = connector.data_entities_processor.data_store_provider.write_claim_chunk

    await connector._reread_owed_data_sources()

    bodies = [c.kwargs for c in datasource.query_data_source_by_id.await_args_list]
    assert [b["data_source_id"] for b in bodies] == [world.DS_DEALS] * 2
    assert bodies[1]["request_body"]["start_cursor"] == "c2"
    written = [r.record_id for call in write.await_args_list for r in call.args[3]]
    assert written == [stored[DEAL_ROW["id"]].id, stored[SECOND_DEAL["id"]].id]
    assert all(r.values for call in write.await_args_list for r in call.args[3])
    assert _owed(connector, points) == []


@pytest.mark.usefixtures("writing", "floor")
@pytest.mark.parametrize("failure", ["query", "claims"])
async def test_a_read_that_does_not_complete_leaves_the_data_source_owed(failure: str) -> None:
    connector, _, points = await _registered([])
    await points.update_sync_point(connector._reread_sync_point_key(), {"dataSources": json.dumps([world.DS_DEALS])})
    datasource = connector._get_fresh_datasource.return_value
    failed = SimpleNamespace(success=False, status_code=502, error="boom", data=None)
    datasource.query_data_source_by_id = AsyncMock(side_effect=[
        _query_answer([DEAL_ROW], more="c2"), failed if failure == "query" else _query_answer([])])
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=_row_record(DEAL_ROW))
    if failure == "claims":
        connector.data_entities_processor.data_store_provider.write_claim_chunk = AsyncMock(
            side_effect=RuntimeError("store down"))

    await connector._reread_owed_data_sources()

    assert _owed(connector, points) == [world.DS_DEALS]


def _answer(rows: list[dict[str, Any]], **extra: Any) -> SimpleNamespace:  # noqa: ANN401
    body = {"object": "list", "results": rows, "has_more": False, "next_cursor": None, **extra}
    return SimpleNamespace(success=True, status_code=200, error=None, data=SimpleNamespace(json=lambda: body))


async def _owing_deals(answers: list[Any]) -> tuple[Any, _Points]:
    connector, _, points = await _registered([])
    await points.update_sync_point(connector._reread_sync_point_key(), {"dataSources": json.dumps([world.DS_DEALS])})
    connector._get_fresh_datasource.return_value.query_data_source_by_id = AsyncMock(side_effect=answers)
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=_row_record(DEAL_ROW))
    return connector, points


@pytest.mark.usefixtures("writing", "floor")
async def test_a_query_capped_at_its_result_limit_writes_what_it_reached_and_stays_owed() -> None:
    capped = {"request_status": {"type": "incomplete", "incomplete_reason": "query_result_limit_reached"}}
    connector, points = await _owing_deals([_answer([DEAL_ROW], has_more=True, next_cursor="c2", **capped),
                                            _answer([SECOND_DEAL], **capped)])
    await connector._reread_owed_data_sources()
    assert connector.data_entities_processor.data_store_provider.write_claim_chunk.await_count == 2
    assert _owed(connector, points) == [world.DS_DEALS]


@pytest.mark.usefixtures("writing", "floor")
@pytest.mark.parametrize("cursor", [None, "c1"])
async def test_more_pages_that_cannot_be_reached_leave_the_data_source_owed(cursor: str | None) -> None:
    pages = [_answer([DEAL_ROW], has_more=True, next_cursor="c1")] if cursor else []
    pages.append(_answer([DEAL_ROW], has_more=True, next_cursor=cursor))
    connector, points = await _owing_deals(pages)
    await connector._reread_owed_data_sources()
    assert connector._get_fresh_datasource.return_value.query_data_source_by_id.await_count == len(pages)
    assert _owed(connector, points) == [world.DS_DEALS]


@pytest.mark.usefixtures("writing", "floor")
async def test_a_refused_token_reaches_the_sync_to_be_refreshed() -> None:
    refused = SimpleNamespace(success=False, status_code=401, error="HTTP 401", data=SimpleNamespace(status=401))
    connector, points = await _owing_deals([refused])
    with pytest.raises(connector_module.ApiCallError):
        await connector._reread_owed_data_sources()
    assert _owed(connector, points) == [world.DS_DEALS]


@pytest.mark.usefixtures("writing", "floor")
async def test_the_values_are_stamped_with_the_answer_s_version_not_the_stored_row_s() -> None:
    newer = connector_module._row_read_version(1_700_000_040_000, 1_700_000_045_000)
    connector, points = await _owing_deals([_answer([DEAL_ROW])])
    stored = _row_record(DEAL_ROW)
    stored.source_version = newer  # a reindex stored a later read between the query and the lookup
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=stored)

    await connector._reread_owed_data_sources()

    (read,) = connector.data_entities_processor.data_store_provider.write_claim_chunk.await_args.args[3]
    edited = connector_module.parse_timestamp(ANSWERED_EDIT)
    assert edited <= read.read_at < edited + 60_000 < newer
    assert _owed(connector, points) == []


@pytest.mark.usefixtures("writing", "floor")
async def test_a_row_answered_without_its_edit_time_leaves_the_data_source_owed() -> None:
    bare = {k: v for k, v in DEAL_ROW.items() if k != "last_edited_time"}
    connector, points = await _owing_deals([_answer([bare])])
    await connector._reread_owed_data_sources()
    assert not connector.data_entities_processor.data_store_provider.write_claim_chunk.await_count
    assert _owed(connector, points) == [world.DS_DEALS]
