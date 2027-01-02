"""Jira Cloud: a custom field retyped or renumbered owes every project a whole listing, stored before the catalog save,
and the next sync lists each project with no lower bound until that listing completes."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.sources.atlassian.jira_cloud import connector as jira
from app.connectors.sources.atlassian.jira_cloud.connector import (
    ATTRIBUTES_REREAD_SYNC_KEY,
    ISSUE_PLACEMENT,
)
from app.models import entities
from app.modules.attributes import catalog_store as cs
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.definition import AttributeType
from app.services.graph_db import attr_rev
from tests.unit.connectors.sources.test_jira_cloud_connector import _make_mock_response
from tests.unit.connectors.sources.test_jira_cloud_custom_attributes import (
    FIELD_LIST,
    _connector,
)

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
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))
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
        if kw.get("issue_ids") or kw.get("parent_ids") or (kw.get("stored_only") and not kw.get("rebuild_unchanged")):
            return
        asked.append({"since": resume_from_timestamp, "last_sync_time": last_sync_time,
                      "every_issue": bool(kw.get("rebuild_unchanged")), "stored_too": bool(kw.get("stored_only"))})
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
    assert asked[-1] == {"since": None, "last_sync_time": None, "every_issue": True, "stored_too": True}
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
        if kw.get("issue_ids") or kw.get("parent_ids") or (kw.get("stored_only") and not kw.get("rebuild_unchanged")):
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


@pytest.mark.asyncio
async def test_a_retried_issue_is_built_again_though_jira_reports_it_unchanged() -> None:
    from tests.unit.connectors.sources.test_jira_cloud_connector import (
        _make_connector,
        _make_issue,
    )

    connector = _make_connector()
    connector.site_url = "https://company.atlassian.net"
    connector.indexing_filters = None
    existing = MagicMock(id="rec-1", version=1, is_placeholder=False, source_updated_at=1705401045000)
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
    connector._handle_attachment_deletions_from_changelog = AsyncMock(return_value=[])
    connector._fetch_issue_attachments = AsyncMock(return_value=[])
    issue = _make_issue(updated="2024-01-16T10:30:45.000+0000")

    assert (await connector._build_issue_records([issue], "proj-1", []))[0] == [], "a listing skips it"
    rebuilt, _ = await connector._build_issue_records([issue], "proj-1", [], rebuild_unchanged=True)
    assert [(r.version, changed) for r, _p, changed in rebuilt][:1] == [(1, False)]


@pytest.mark.asyncio
async def test_the_retry_read_asks_for_unchanged_issues_too() -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    points = _with_points(connector)
    points.saved["project_PROJ"] = {"last_sync_time": 5, "last_issue_updated": 1_700_000_000_000,
                                    "issue_placement": ISSUE_PLACEMENT, "issues_to_retry": json.dumps(["10001"])}
    _walking(connector, points)
    retried: list[dict[str, Any]] = []
    walk = connector._fetch_issues_batched

    def fetch(*a: object, **kw: object) -> AsyncIterator:
        if kw.get("issue_ids"):
            retried.append(kw)
        return walk(*a, **kw)

    connector._fetch_issues_batched = fetch
    await connector._sync_project_issues(MagicMock(short_name="PROJ", external_group_id="P1"), [], 1)
    assert [(kw["issue_ids"], kw.get("rebuild_unchanged")) for kw in retried] == [(["10001"], True)]


def _owed_project(points: _Points, **checkpoint: Any) -> None:  # noqa: ANN401
    points.saved["project_PROJ"] = {"last_sync_time": 5, "last_issue_updated": 1_700_000_000_000,
                                    "issue_placement": ISSUE_PLACEMENT, "issues_to_retry": json.dumps([]), **checkpoint}
    points.saved[ATTRIBUTES_REREAD_SYNC_KEY] = {"token": "t1"}


@pytest.mark.asyncio
async def test_the_listing_is_marked_done_only_after_the_issues_it_could_not_write_are_saved() -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    points = _with_points(connector)
    _owed_project(points)
    _walking(connector, points)
    walk = connector._fetch_issues_batched
    writes: list[tuple[Any, Any]] = []
    update = points.update

    async def noting(key: str, data: dict[str, Any]) -> None:
        await update(key, data)
        held = points.saved.get("project_PROJ", {})
        writes.append((held.get("issues_to_retry"), held.get("attributes_reread")))

    connector.issues_sync_point.update_sync_point = AsyncMock(side_effect=noting)

    async def failing_one(*a: object, **kw: object) -> AsyncIterator:
        async for batch in walk(*a, **kw):
            connector._issues_to_retry.add("10001")  # an unchanged issue that did not build
            yield batch

    connector._fetch_issues_batched = failing_one
    stats = await connector._sync_project_issues(MagicMock(short_name="PROJ", external_group_id="P1"), [], 1)
    marks = [i for i, (_retry, mark) in enumerate(writes) if mark == "t1"]
    saved = [i for i, (retry, _mark) in enumerate(writes) if retry and json.loads(retry) == ["10001"]]
    assert marks and saved and saved[0] < marks[0]
    assert all(json.loads(writes[i][0] or "[]") == ["10001"] for i in marks), "never marked without the retry"
    assert json.loads(points.saved["project_PROJ"]["issues_to_retry"]) == ["10001"]
    assert stats["listed_whole"] and not stats["reread_covered"], "covered only once the retry is written"


@pytest.mark.asyncio
@pytest.mark.parametrize(("retry", "covered"), [([], True), (["10001"], False)])
async def test_a_project_that_met_the_retype_in_an_earlier_run_is_covered_while_nothing_is_left_to_retry(
    retry: list[str], covered: bool,
) -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    points = _with_points(connector)
    _owed_project(points, attributes_reread="t1")
    _walking(connector, points)
    if retry:
        walk = connector._fetch_issues_batched

        async def still_failing(*a: object, **kw: object) -> AsyncIterator:
            async for batch in walk(*a, **kw):
                connector._issues_to_retry.update(retry)
                yield batch

        connector._fetch_issues_batched = still_failing
    stats = await connector._sync_project_issues(MagicMock(short_name="PROJ", external_group_id="P1"), [], 1)
    assert not stats["listed_whole"]
    assert stats["reread_covered"] is covered


@pytest.mark.asyncio
@pytest.mark.usefixtures("claims_on")
async def test_listings_split_over_two_runs_index_chunk_one_but_not_the_values_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    _with_points(connector)
    await connector._load_attribute_fields()
    recorded: list[bool] = []
    kit_type = type(connector._attribute_kit())
    record = kit_type.record_coverage

    async def noting(self: Any, *a: object, **kw: Any) -> bool:  # noqa: ANN401
        recorded.append(kw["complete"])
        return await record(self, *a, **kw)

    monkeypatch.setattr(kit_type, "record_coverage", noting)

    class _Project:
        def __init__(self, pid: str) -> None:
            self.external_group_id = pid

    projects = [(_Project("P1"), None), (_Project("P2"), None)]
    first = await connector._record_attribute_coverage(projects, {
        "listed_whole_project_ids": {"P1"}, "reread_covered_project_ids": {"P1"}, "failed_project_keys": ["B"]})
    second = await connector._record_attribute_coverage(projects, {
        "listed_whole_project_ids": {"P2"}, "reread_covered_project_ids": {"P1", "P2"}, "failed_project_keys": []})
    assert recorded == [False, True]
    assert (first, second) == (False, False), "the passes read only this run's issues"


def _ticket(issue_id: str, *, changed: bool) -> tuple[Any, list, bool]:
    ticket = MagicMock(spec=jira.TicketRecord)
    ticket.external_record_id = issue_id
    return ticket, [], changed


@pytest.mark.asyncio
async def test_a_retype_listing_reads_every_stored_issue_and_settles_the_children_of_changed_parents() -> None:
    connector = _connector(_make_mock_response(200, FIELD_LIST))
    points = _with_points(connector)
    _owed_project(points)
    _walking(connector, points)
    listing: list[dict[str, Any]] = []

    async def fetch(*_a: object, **kw: Any) -> AsyncIterator:  # noqa: ANN401
        if kw.get("issue_ids") or kw.get("parent_ids") or (kw.get("stored_only") and not kw.get("rebuild_unchanged")):
            return
        listing.append(kw)
        connector._subtask_ids.add("30")  # a sub-task names no children
        yield [_ticket("10", changed=True), _ticket("20", changed=False), _ticket("30", changed=True)], False, 5

    connector._fetch_issues_batched = fetch
    await connector._sync_project_issues(MagicMock(short_name="PROJ", external_group_id="P1"), [], 1)

    (kw,) = listing
    assert kw["stored_only"] and kw["rebuild_unchanged"] and not kw.get("is_new_project")
    settled = [c.args[4] for c in connector._settle_subtasks.await_args_list]
    assert settled == [["10"]], "the changed parent's children, never the unchanged one's or a sub-task's"


@pytest.mark.asyncio
async def test_a_stored_issue_the_date_filters_now_leave_out_is_built_in_the_retype_listing() -> None:
    from tests.unit.connectors.sources.test_jira_cloud_connector import (
        _make_connector,
        _make_issue,
    )

    connector = _make_connector()
    connector.site_url = "https://company.atlassian.net"
    connector.indexing_filters = None
    connector._date_filters_admit = MagicMock(return_value=False)
    existing = MagicMock(id="rec-1", version=1, is_placeholder=False, source_updated_at=1705401045000)
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=existing)
    connector._handle_attachment_deletions_from_changelog = AsyncMock(return_value=[])
    connector._fetch_issue_attachments = AsyncMock(return_value=[])
    issue = _make_issue(updated="2024-01-16T10:30:45.000+0000")

    built, _ = await connector._build_issue_records([issue], "proj-1", [], stored_only=True, rebuild_unchanged=True)
    assert built and built[0][2] is False
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    unstored, _ = await connector._build_issue_records([issue], "proj-1", [], stored_only=True, rebuild_unchanged=True)
    assert unstored == [], "an issue never stored still waits for the filters to let it in"
