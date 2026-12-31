"""Jira Cloud: a custom field retyped or renumbered owes every project a whole listing, stored before the catalog save,
and the next sync lists each project with no lower bound until that listing completes."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.atlassian.jira_cloud import connector as jira
from app.connectors.sources.atlassian.jira_cloud.connector import ATTRIBUTES_REREAD_SYNC_KEY, ISSUE_PLACEMENT
from app.models import entities
from app.modules.attributes import catalog_store as cs
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.definition import AttributeType
from app.services.graph_db import attr_rev
from tests.unit.connectors.sources.test_jira_cloud_connector import _make_mock_response
from tests.unit.connectors.sources.test_jira_cloud_custom_attributes import FIELD_LIST, _connector

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_CT = "com.atlassian.jira.plugin.system.customfieldtypes:"
ORG, CONNECTOR = "org-cov-1", "conn-jira-cov"
POINTS = "conn-jira-cov/customfield_10016"
RETYPED = [{**FIELD_LIST[0], "schema": {"type": "string", "custom": _CT + "textfield"}}, *FIELD_LIST[1:]]


class _Floor:
    def __init__(self) -> None:
        self.value: int | None = None

    async def read(self) -> int | None:
        return self.value

    async def raise_to(self, count: int) -> None:
        self.value = max(self.value or 0, count)


class _Points:
    """The connector's issue sync points, by key; ``fail`` names keys whose write fails."""

    def __init__(self) -> None:
        self.saved: dict[str, dict[str, Any]] = {}
        self.fail: set[str] = set()
        self.on_write: list[str] = []

    async def read(self, key: str) -> dict[str, Any]:
        return dict(self.saved.get(key) or {})

    async def update(self, key: str, data: dict[str, Any]) -> None:
        if key in self.fail:
            raise ConnectionError("sync points down")
        self.on_write.append(key)
        self.saved[key] = {**self.saved.get(key, {}), **data}


@pytest.fixture
def claims_on(monkeypatch: pytest.MonkeyPatch) -> _Floor:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTES_WRITE", True)
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    floor = _Floor()
    monkeypatch.setattr(jira, "type_gen_floor", lambda *_a: floor)
    return floor


def _with_points(connector: Any) -> _Points:  # noqa: ANN401
    points = _Points()
    connector.issues_sync_point = MagicMock()
    connector.issues_sync_point.read_sync_point = AsyncMock(side_effect=points.read)
    connector.issues_sync_point.update_sync_point = AsyncMock(side_effect=points.update)
    return points


async def _stored_type(connector: Any) -> AttributeType:  # noqa: ANN401
    stored = await GenerationalCatalogStore(connector.config_service).load_scope(ORG, CONNECTOR)
    return {d.key: d.type for d in stored}[POINTS]


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_retype_owes_every_project_a_whole_listing_before_the_catalog_is_saved() -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    points = _with_points(connector)
    await connector._load_attribute_fields()
    assert ATTRIBUTES_REREAD_SYNC_KEY not in points.saved, "a first registration owes nothing"
    gen_at_owe: list[int] = []
    owe = points.update

    async def noting(key: str, data: dict[str, Any]) -> None:
        if key == ATTRIBUTES_REREAD_SYNC_KEY:
            gen_at_owe.append(await GenerationalCatalogStore(connector.config_service).type_gen(ORG, CONNECTOR))
        await owe(key, data)

    connector.issues_sync_point.update_sync_point = AsyncMock(side_effect=noting)
    before = await GenerationalCatalogStore(connector.config_service).type_gen(ORG, CONNECTOR)
    connector.data_source.get_fields = AsyncMock(return_value=_make_mock_response(200, RETYPED))
    await connector._load_attribute_fields()
    assert points.saved[ATTRIBUTES_REREAD_SYNC_KEY]["token"]
    assert gen_at_owe == [before], "owed before the save published a new count"
    assert await _stored_type(connector) is AttributeType.KEYWORD


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_failed_owe_saves_nothing() -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    points = _with_points(connector)
    await connector._load_attribute_fields()
    points.fail.add(ATTRIBUTES_REREAD_SYNC_KEY)
    connector.data_source.get_fields = AsyncMock(return_value=_make_mock_response(200, RETYPED))
    await connector._load_attribute_fields()
    assert await _stored_type(connector) is AttributeType.NUMBER, "the retype is seen again by the next run"
    assert connector._attribute_fields == {}


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_the_owe_survives_a_run_cut_off_between_it_and_the_save(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    points = _with_points(connector)
    await connector._load_attribute_fields()
    connector.data_source.get_fields = AsyncMock(return_value=_make_mock_response(200, RETYPED))

    async def cut_off(*_a: object, **_kw: object) -> None:
        raise ConnectionError("process stopped")

    monkeypatch.setattr(cs.GenerationalCatalogStore, "save_scope", cut_off)
    await connector._load_attribute_fields()
    assert points.saved[ATTRIBUTES_REREAD_SYNC_KEY]["token"]


def _walking(connector: Any, points: _Points) -> list[dict[str, Any]]:  # noqa: ANN401
    connector._load_issue_security = AsyncMock(return_value=jira.IssueSecurityContext(knowledge=jira.SchemeKnowledge.NONE))
    connector._process_new_records = AsyncMock()
    connector._settle_subtasks = AsyncMock(return_value=[])
    asked: list[dict[str, Any]] = []

    async def fetch(_key: str, _pid: str, _users: object, last_sync_time: object = None,
                    resume_from_timestamp: object = None, **kw: object) -> AsyncIterator:
        if kw.get("issue_ids") or kw.get("parent_ids") or kw.get("stored_only"):
            return
        asked.append({"since": resume_from_timestamp, "last_sync_time": last_sync_time,
                      "every_issue": kw.get("is_new_project")})
        yield [], False, 1_700_000_100_000

    connector._fetch_issues_batched = fetch
    return asked


@pytest.mark.asyncio
async def test_the_next_sync_lists_an_owed_project_whole_and_clears_it_only_after() -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    points = _with_points(connector)
    points.saved["project_PROJ"] = {"last_sync_time": 5, "last_issue_updated": 1_700_000_000_000,
                                    "issue_placement": ISSUE_PLACEMENT, "issues_to_retry": json.dumps([])}
    points.saved[ATTRIBUTES_REREAD_SYNC_KEY] = {"token": "t1"}
    asked = _walking(connector, points)
    project = MagicMock(short_name="PROJ", external_group_id="P1")

    stats = await connector._sync_project_issues(project, [], 1)
    assert asked[-1] == {"since": None, "last_sync_time": None, "every_issue": True}
    assert stats["listed_whole"] and not stats["is_new_project"]
    assert points.saved["project_PROJ"]["attributes_reread"] == "t1"

    await connector._sync_project_issues(project, [], 1)
    assert asked[-1]["since"] is not None and not asked[-1]["every_issue"], "cleared: incremental again"


@pytest.mark.asyncio
async def test_a_listing_that_does_not_complete_leaves_the_project_owed() -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    points = _with_points(connector)
    points.saved["project_PROJ"] = {"last_sync_time": 5, "last_issue_updated": 1_700_000_000_000,
                                    "issue_placement": ISSUE_PLACEMENT}
    points.saved[ATTRIBUTES_REREAD_SYNC_KEY] = {"token": "t1"}
    _walking(connector, points)

    async def stops(*_a: object, **kw: object) -> AsyncIterator:
        if kw.get("issue_ids") or kw.get("parent_ids") or kw.get("stored_only"):
            return
        raise ConnectionError("Jira down")
        yield  # pragma: no cover

    connector._fetch_issues_batched = stops
    with pytest.raises(ConnectionError):
        await connector._sync_project_issues(MagicMock(short_name="PROJ", external_group_id="P1"), [], 1)
    assert "attributes_reread" not in points.saved["project_PROJ"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_a_project_listed_whole_for_a_retype_counts_toward_coverage() -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    _with_points(connector)
    await connector._load_attribute_fields()

    class _Project:
        external_group_id = "P1"

    assert await connector._record_attribute_coverage(
        [(_Project(), None)], {"full_sync_project_ids": set(), "listed_whole_project_ids": {"P1"},
                               "failed_project_keys": []})
