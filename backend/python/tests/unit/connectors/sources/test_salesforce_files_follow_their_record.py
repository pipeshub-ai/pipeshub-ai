"""When a deal, a case or a task changes its account, the files on it stay with its readers, whatever Salesforce answers.

A file takes its access from its record only while both are in one record group, and otherwise from its own group: an
account, which more people read than the deal, or "Unlinked Deals", which everybody reads. The deal, case, task and file
steps and the entities processor are real. Salesforce is an in-memory org that can refuse an object.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.models.entities import Record, RecordType
from app.sources.client.salesforce.salesforce import SalesforceResponse
from tests.support.trash_store import LIVE
from tests.unit.connectors.sources.test_salesforce_private_files import (
    ANA,
    OPEN,
    PRIVATE,
    _OrgWithMarks,
)
from tests.unit.connectors.sources.test_salesforce_private_files import (
    _World as _WorldWithMarks,
)
from tests.unit.connectors.sources.test_salesforce_restored_items import (
    DEAL,
    NOTES,
    TASK,
    _now,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

CASE, SCAN = "500000000000001AAA", "069000000000005AAA"
ACME, GLOBEX = "001000000000001AAA", "001000000000002AAA"
NO_ACCOUNT = {"Opportunity": "UNASSIGNED-DEAL", "Case": "UNASSIGNED-CASE", "Task": "UNASSIGNED-TASK"}
FILES = "ContentVersion"


class _RefusingOrg(_OrgWithMarks):
    def __init__(self) -> None:
        super().__init__()
        self.refused: set[str] = set()

    def _query(self, q: str, *, deleted: bool) -> SalesforceResponse:
        if any(f" FROM {sobject}" in q for sobject in self.refused):
            return SalesforceResponse(success=False, error="HTTP 500", status_code=500)
        return super()._query(q, deleted=deleted)


class _World(_WorldWithMarks):
    case_file = f"{SCAN}-{CASE}"

    def __init__(self) -> None:
        super().__init__()
        rows = self.org.rows
        self.org = _RefusingOrg()
        self.org.rows = rows
        self.connector.data_source = self.org
        self.org.add("Case", CASE, CaseNumber="00001", Subject="Login", Status="New")
        self.org.add_file(SCAN, "scan.pdf", CASE, "Case")
        self.org.rows["ContentDocument"][SCAN].update(OwnerId=ANA, SharingPrivacy=OPEN)
        self.files_group = f"{self.trash.org_id}-files"

    def change(self, sobject: str, record: str, **fields: object) -> None:
        self.org.rows[sobject][record].update(fields, LastModifiedDate=_now(), SystemModstamp=_now())

    def put_under(self, account: str | None, sobject: str, record: str) -> None:
        self.change(sobject, record, AccountId=account, Account={"Name": "An account"} if account else None)

    async def sync_without(self, *refused: str) -> None:
        self.org.refused = set(refused)
        with pytest.raises(IncompleteSyncError):
            await self.connector.run_sync()
        self.org.refused = set()

    def placed(self, item: str) -> tuple[str, set[str]]:
        """The record group a file is in, and what it takes its access from."""
        return self.trash.row(item)["externalGroupId"], self.trash.inherits_from(item)


@pytest.fixture
def world() -> _World:
    return _World()


MOVES = [
    ("Opportunity", DEAL, _World.item, None, ACME),
    ("Opportunity", DEAL, _World.item, ACME, None),
    ("Opportunity", DEAL, _World.item, ACME, GLOBEX),
    ("Case", CASE, _World.case_file, None, ACME),
    ("Case", CASE, _World.case_file, ACME, None),
]


@pytest.mark.parametrize(("sobject", "record", "item", "before", "after"), MOVES,
                         ids=["deal gets one", "deal loses it", "deal gets another", "case gets one", "case loses it"])
async def test_the_file_moves_with_its_record_while_files_are_refused(
    world: _World, sobject: str, record: str, item: str, before: str | None, after: str | None,
) -> None:
    world.put_under(before, sobject, record)
    await world.sync()
    assert world.placed(item) == (before or NO_ACCOUNT[sobject], {record})

    world.put_under(after, sobject, record)
    await world.sync_without(FILES)

    assert world.placed(item) == (after or NO_ACCOUNT[sobject], {record})


@pytest.mark.parametrize("put_on", [CASE, None], ids=["another record", "none"])
async def test_the_file_of_a_task_that_is_put_elsewhere_too(world: _World, put_on: str | None) -> None:
    world.put_under(ACME, "Case", CASE)
    await world.sync()
    assert world.placed(world.task_file) == ("UNASSIGNED-DEAL", {TASK})

    world.change("Task", TASK, WhatId=put_on, What={"Type": "Case"} if put_on else None)
    await world.sync_without(FILES)

    assert world.placed(world.task_file) == (ACME if put_on else "UNASSIGNED-TASK", {TASK})


def _after_each_write(world: _World, item: str, look: Callable[[], None]) -> None:
    for name in ("on_record_content_update", "on_record_metadata_update"):
        write = getattr(world.trash.processor, name)

        async def writes(record: Record, write: Callable[[Record], Awaitable[None]] = write) -> None:
            await write(record)
            look()
        setattr(world.trash.processor, name, writes)


async def test_no_write_in_between_opens_it(world: _World) -> None:
    await world.sync()
    seen: list[set[str]] = []
    _after_each_write(world, world.item, lambda: seen.append(world.trash.inherits_from(world.item)))

    world.put_under(ACME, "Opportunity", DEAL)
    await world.sync()

    assert {DEAL} in seen
    assert {world.files_group} in seen
    assert all(above in ({DEAL}, {world.files_group}) for above in seen), seen
    assert world.trash.group_readers(world.files_group) == set()


@pytest.mark.parametrize("lost", ["the deal", "the file after it"])
async def test_a_write_that_fails_leaves_it_closed_and_the_next_sync_puts_it_back(
    world: _World, lost: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await world.sync()
    name = "on_record_content_update" if lost == "the deal" else "on_record_metadata_update"
    write = getattr(world.trash.processor, name)

    async def fails(record: Record) -> None:
        if record.external_record_id in (DEAL, world.item) and record.external_record_group_id == ACME:
            raise RuntimeError("the store went away")
        await write(record)

    world.put_under(ACME, "Opportunity", DEAL)
    with monkeypatch.context() as m, pytest.raises(RuntimeError, match="the store went away"):
        m.setattr(world.trash.processor, name, fails)
        await world.connector.run_sync()
    assert world.placed(world.item) == (world.files_group, {world.files_group})

    await world.sync_without(FILES)

    assert world.placed(world.item) == (ACME, {DEAL})


class TestLeftBehindByAnEarlierVersion:
    @staticmethod
    async def staged(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        """The deal moved, nothing of its files was written with it, and Salesforce refused the file step."""
        async def the_record_alone(record: Record, _stored: dict[str, Any]) -> None:
            await world.trash.processor.on_record_content_update(record)

        await world.sync()
        world.put_under(ACME, "Opportunity", DEAL)
        with monkeypatch.context() as m:
            m.setattr(world.connector, "_write_with_its_files", the_record_alone, raising=False)
            await world.sync_without(FILES)
        assert world.placed(world.item) == ("UNASSIGNED-DEAL", {"UNASSIGNED-DEAL"}), "open to everybody"
        for key, point in world.trash.graph.sync_points.items():
            if key.endswith("/files_layout"):
                point.pop("withRecords", None)

    async def test_the_first_sync_puts_it_back_while_files_are_refused(
        self, world: _World, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await self.staged(world, monkeypatch)

        await world.sync_without(FILES)

        assert world.placed(world.item) == (ACME, {DEAL})
        assert world.trash.row(world.item)["externalParentId"] == DEAL

    async def test_and_while_salesforce_answers_nothing(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        await self.staged(world, monkeypatch)

        async def spent() -> str:
            raise RuntimeError("REQUEST_LIMIT_EXCEEDED")

        monkeypatch.setattr(world.connector, "_get_api_version", spent)
        with pytest.raises(RuntimeError):
            await world.connector.run_sync()

        assert world.placed(world.item) == (ACME, {DEAL})


async def test_the_files_of_a_deleted_record_are_not_left_to_its_group(world: _World) -> None:
    """With the trash switched off, and the check that takes out files without a link refused in the same sync."""
    await world.sync()
    world.trash.processor.config_service.get_config.return_value = {"featureFlags": {"ENABLE_SOFT_DELETE": False}}
    world.org.set_deleted(DEAL, deleted=True)
    world.org.set_deleted(f"{NOTES}-{TASK}", deleted=True)      # its task goes with it, and the link of that file

    await world.sync_without("ContentDocumentLink")

    assert world.where(DEAL, world.item, TASK, world.task_file) == [None] * 4
    assert world.where(CASE, world.case_file) == [LIVE] * 2


async def test_a_private_file_keeps_its_own_readers(world: _World) -> None:
    world.mark(PRIVATE)
    await world.sync()

    world.put_under(ACME, "Opportunity", DEAL)
    await world.sync_without(FILES)

    assert world.placed(world.item) == (ACME, set())
    assert world.trash.readers(world.item) == {"ana@example.com"}


async def test_the_stored_files_are_looked_through_only_when_one_can_be_elsewhere(
    world: _World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    listed: list[Any] = []
    read = world.trash.processor.get_records_by_record_type

    async def lists(connector_id: str, record_type: RecordType) -> list[Record]:
        listed.append(record_type)
        return await read(connector_id, record_type)

    monkeypatch.setattr(world.trash.processor, "get_records_by_record_type", lists)
    await world.sync()
    assert listed == [RecordType.FILE], "once after the update"

    world.put_under(ACME, "Opportunity", DEAL)
    await world.sync()
    await world.sync()
    assert listed == [RecordType.FILE]

    world.put_under(GLOBEX, "Opportunity", DEAL)
    await world.sync_without(FILES)
    await world.sync()
    assert listed == [RecordType.FILE] * 2, "a sync that ended before the file step"
