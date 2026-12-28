"""A page restored in Notion comes back from our trash: the personal connector, the company-wide one, and that one in
per-user mode, where each person's own credential says what they can open.

The connectors and the entities processor are real. Notion is an in-memory workspace, and our store keeps what a sync
deletes in the trash (``tests/support/trash_store.py``).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from app.connectors.core.base.user_access import UserConnection
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.notion.connector import NotionConnector
from app.connectors.sources.notion.per_user import active_connection
from app.connectors.sources.notion_personal.connector import NotionPersonalConnector
from tests.support.trash_store import LIVE, TRASH, RestoredItemContract, TrashWorld
from tests.unit.connectors.sources.test_notion_personal_full_sync_coverage import (
    T2,
    WORKSPACE,
    FakeNotion,
    FakeSyncPoints,
    _Response,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

ANN, BEN = "ann@example.com", "ben@example.com"
CONNECTOR_ID = "notion-1"
REPORT_FILES = ("blk-report", "ca_c-report_report.pdf")      # attached to the page, and to a comment on it


class _View(FakeNotion):
    """What one person's credential shows of the workspace: everything but what is hidden from them."""

    def __init__(self, workspace: FakeNotion) -> None:
        self.__dict__.update(workspace.__dict__)
        self.unlisted = set()

    async def retrieve_page(self, page_id: str) -> _Response:
        return _Response(None, 404) if page_id in self.unlisted else await super().retrieve_page(page_id)


class _Workspace:
    """The page ``notes``, and ``report`` with files. ``home`` was edited later, so a sync that reads what was edited
    since the last one reaches neither."""

    item = "notes"
    version_step = 0

    def __init__(self) -> None:
        self.notion = FakeNotion()
        self.notion.page("home", edited=T2)
        self.notion.page("notes")
        self.notion.page("report")
        self.notion.attachment("report", "blk-report")
        self.notion.comment_file("report", "c-report", "report.pdf")
        self.trash = TrashWorld(CONNECTOR_ID)
        self.ids = {email: self.trash.add_user(email) for email in (ANN, BEN)}
        self.connector = self._build()
        self.connector._assert_required_capabilities = AsyncMock()
        self.connector.pages_sync_point = FakeSyncPoints()
        self.connector.notify = AsyncMock()

    def _build(self) -> NotionConnector:
        raise NotImplementedError

    def _args(self, scope: str) -> tuple:
        config = AsyncMock()
        config.get_config.return_value = None
        return (
            logging.getLogger("test.notion"), self.trash.processor, self.trash.provider, config, CONNECTOR_ID, scope,
            self.ids[ANN],
        )

    async def sync(self) -> None:
        await self.connector.run_sync()
        assert not self.connector._failed_pages

    def delete(self, *others: str) -> None:
        for name in others or ("notes",):
            (self.notion.pages.get(name) or self.notion.data_sources[name])["in_trash"] = True

    def restore(self, *others: str) -> None:
        for name in others or ("notes",):
            (self.notion.pages.get(name) or self.notion.data_sources[name])["in_trash"] = False

    def where(self, *items: str) -> list[str | None]:
        return [self.trash.where(item) for item in items]


class _Personal(_Workspace):
    def _build(self) -> NotionConnector:
        connector = NotionPersonalConnector(*self._args("personal"))
        connector.creator_email = ANN
        connector._get_fresh_datasource = AsyncMock(return_value=self.notion)
        return connector


class _CompanyWide(_Workspace):
    def _build(self) -> NotionConnector:
        connector = NotionConnector(*self._args("team"))
        connector._get_fresh_datasource = AsyncMock(return_value=self.notion)
        connector._sync_users = AsyncMock()
        connector._register_authenticated_identity = AsyncMock()
        return connector


class _PerUser(_Workspace):
    """Ann and Ben are both connected; a sync runs one pass for each, with their own credential."""

    def _build(self) -> NotionConnector:
        connector = NotionConnector(*self._args("team"))
        self.views = {email: _View(self.notion) for email in (ANN, BEN)}
        connector._get_fresh_datasource = AsyncMock(side_effect=self._datasource)
        connector._load_access_mode = AsyncMock(return_value=True)
        connector._connect_through_connector_sign_in = AsyncMock(return_value=True)
        connector._update_connection = AsyncMock(return_value=True)
        for name in ("_load_bot_user_ids", "_save_member_list", "_send_due_reminders"):
            setattr(connector, name, AsyncMock())
        return connector

    def _datasource(self) -> FakeNotion:
        connection = active_connection()
        return self.notion if connection is None else self.views[connection.email]

    def connections(self) -> list[UserConnection]:
        return [
            UserConnection(user_id=self.ids[email], email=email, token=f"tok-{email}", source_user_id=f"n-{email}",
                           source_email=email, workspace_id=WORKSPACE, connected_at=1)
            for email in (ANN, BEN)
        ]


MODES = [_Personal, _CompanyWide, _PerUser]


@pytest.fixture(autouse=True)
def no_filters() -> Iterator[None]:
    filters = AsyncMock(return_value=(FilterCollection(), FilterCollection()))
    with patch("app.connectors.sources.notion.connector.load_connector_filters", filters), \
            patch("app.connectors.sources.notion_personal.connector.load_connector_filters", filters):
        yield


@pytest.fixture
def per_user(monkeypatch: pytest.MonkeyPatch) -> _PerUser:
    world = _PerUser()
    monkeypatch.setattr(
        "app.connectors.sources.notion.connector.list_connections", AsyncMock(return_value=world.connections())
    )
    return world


class TestNotion(RestoredItemContract):
    @pytest.fixture(params=MODES, ids=["personal", "company", "per-user"])
    def source(self, request: pytest.FixtureRequest) -> _Workspace:
        return request.getfixturevalue("per_user") if request.param is _PerUser else request.param()

    async def test_its_files_come_back_with_it(self, source: _Workspace) -> None:
        await source.sync()
        source.trash.settle()
        source.delete("report")
        await source.sync()
        assert source.where("report", *REPORT_FILES) == [TRASH, TRASH, TRASH]

        source.restore("report")
        await source.sync()

        assert source.where("report", *REPORT_FILES) == [LIVE, LIVE, LIVE]
        for file in REPORT_FILES:
            assert source.trash.indexed_again(file)
            assert source.trash.inherits_from(file) == {"report"}

    async def test_edited_after_it_was_restored_it_comes_back_with_the_edit_and_no_old_access(
        self, source: _Workspace,
    ) -> None:
        before = await self.deleted_at_the_source(source)
        source.trash.grant("notes", self.REVOKED)

        source.restore()
        source.notion.edit("notes")
        await source.sync()

        assert source.where("notes") == [LIVE]
        assert source.trash.row("notes")["version"] == before["version"] + 1
        assert self.REVOKED not in source.trash.readers("notes")

    async def test_a_table_comes_back_with_its_rows(self, source: _Workspace) -> None:
        source.notion.database("db", "table", "home")
        source.notion.row("row", "table")
        await source.sync()
        source.delete("table", "row")
        await source.sync()
        assert source.where("table", "row") == [TRASH, TRASH]

        source.restore("table", "row")
        await source.sync()

        assert source.where("table", "row") == [LIVE, LIVE]


async def test_in_per_user_mode_it_comes_back_to_those_who_can_open_it_now(per_user: _PerUser) -> None:
    await per_user.sync()
    assert per_user.trash.readers("notes") == {ANN, BEN}
    per_user.delete()
    await per_user.sync()
    assert per_user.where("notes") == [TRASH]

    per_user.restore()
    per_user.views[ANN].unlisted.add("notes")      # no longer shared with Ann
    await per_user.sync()

    assert per_user.where("notes") == [LIVE]
    assert per_user.trash.readers("notes") == {BEN}


async def test_in_per_user_mode_its_old_copy_leaves_search_and_it_is_indexed_once(per_user: _PerUser) -> None:
    await per_user.sync()
    per_user.trash.settle()
    per_user.trash.row("notes").update(virtualRecordId="old-copy", hasIndexedCopy=True)
    per_user.delete()
    await per_user.sync()
    assert per_user.trash.readers("notes") == set()      # nobody could open it any more
    per_user.trash.settle()

    per_user.restore()
    await per_user.sync()

    row = per_user.trash.row("notes")
    assert row["virtualRecordId"] != "old-copy"
    assert row["hasIndexedCopy"] is False
    assert [key for key, _ in per_user.trash.events].count(row["_key"]) == 1
    assert per_user.trash.readers("notes") == {ANN, BEN}


@pytest.mark.parametrize("edited", [False, True])
async def test_in_per_user_mode_one_a_person_deleted_is_neither_granted_nor_queued(
    per_user: _PerUser, edited: bool,
) -> None:
    await per_user.sync()
    per_user.delete()
    await per_user.sync()
    per_user.trash.settle()
    per_user.trash.deleted_by_user("notes")
    per_user.trash.row("notes")["indexingStatus"] = "NOT_STARTED"      # never indexed before it was deleted
    before = per_user.trash.snapshot("notes")

    per_user.restore()
    if edited:
        per_user.notion.edit("notes")
    await per_user.sync()

    assert per_user.trash.snapshot("notes") == before
    assert per_user.trash.events == []
    assert per_user.trash.readers("notes") == set()
