"""A file marked "Private on Records" is read by its owner and the people it was shared with, not through the record.

The file step, the link step and the entities processor are real. Salesforce is an in-memory org, and the mark, the owner
and the shares change without a new version of the file, as in Salesforce.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.models.entities import AppUser
from tests.support.trash_store import LIVE
from tests.unit.connectors.sources.test_salesforce_restored_items import (
    CONNECTOR_ID,
    DEAL,
    PLAN,
    TASK,
    _Org,
    _Salesforce,
)

OPEN, PRIVATE = "N", "P"
ANA, BO, CY = "005000000000001AAA", "005000000000002AAA", "005000000000003AAA"
ACCOUNT = "001000000000001AAA"


class _OrgWithMarks(_Org):
    """A link answers with its document's mark and owner."""

    def _query(self, q: str, *, deleted: bool) -> Any:  # noqa: ANN401
        answer = super()._query(q, deleted=deleted)
        if " FROM ContentDocumentLink" in q:
            for row in answer.data["records"]:
                document = self.rows["ContentDocument"][row["ContentDocumentId"]]
                row["ContentDocument"] = document.get("answer", {k: document.get(k) for k in ("SharingPrivacy", "OwnerId")})
        return answer


class _World(_Salesforce):
    def __init__(self) -> None:
        super().__init__()
        rows = self.org.rows
        self.org = _OrgWithMarks()
        self.org.rows = rows
        self.connector.data_source = self.org
        self.mark(OPEN)
        for document in self.org.rows["ContentDocument"].values():
            document.update(OwnerId=ANA, SharingPrivacy=OPEN)
        self.known(ana=ANA, bo=BO)

    def known(self, **people: str) -> None:
        """The Salesforce users PipesHub knows, by name."""
        async def users(connector_id: str, *, raise_on_error: bool = False) -> list[AppUser]:
            return [AppUser(app_name="SALESFORCE", connector_id=CONNECTOR_ID, source_user_id=user_id, full_name=name,
                            email=f"{name}@example.com") for name, user_id in people.items()]
        for name in people:
            self.trash.add_user(f"{name}@example.com")
        self.trash.processor.get_all_app_users = users

    def mark(self, privacy: str, document: str = PLAN) -> None:
        self.org.rows["ContentDocument"][document]["SharingPrivacy"] = privacy

    def share(self, user_id: str, document: str = PLAN) -> None:
        self.org.add("ContentDocumentLink", f"{document}-{user_id}", ContentDocumentId=document, LinkedEntityId=user_id,
                     LinkedEntity={"Type": "User"})

    def access(self, item: str | None = None) -> tuple[set[str], set[str]]:
        """What the copy takes its access from, and who holds a grant of its own."""
        item = item or self.item
        return self.trash.inherits_from(item), self.trash.readers(item)


THROUGH_THE_DEAL = ({DEAL}, set())


@pytest.fixture
def world() -> _World:
    return _World()


async def test_an_open_file_is_read_through_its_record(world: _World) -> None:
    world.share(BO)
    await world.sync()

    assert world.access() == THROUGH_THE_DEAL
    assert world.access(world.task_file) == ({TASK}, set())


async def test_a_private_file_is_read_by_its_owner_and_who_it_was_shared_with(world: _World) -> None:
    world.mark(PRIVATE)
    world.share(BO)
    world.share(CY)      # nobody PipesHub knows
    await world.sync()

    assert world.access() == (set(), {"ana@example.com", "bo@example.com"})
    assert world.access(world.task_file) == ({TASK}, set()), "the mark is this file's alone"


@pytest.mark.parametrize("answer", [None, {}, {"SharingPrivacy": None, "OwnerId": ANA}, {"SharingPrivacy": "X"}],
                         ids=["no document", "no fields", "empty", "unknown"])
async def test_a_mark_that_cannot_be_read_counts_as_private(world: _World, answer: dict[str, Any] | None) -> None:
    world.org.rows["ContentDocument"][PLAN]["answer"] = answer
    await world.sync()

    assert world.trash.inherits_from(world.item) == set()


async def test_the_mark_set_later_closes_the_file_and_taken_away_opens_it(world: _World) -> None:
    await world.sync()
    assert world.access() == THROUGH_THE_DEAL
    world.trash.settle()

    world.mark(PRIVATE)
    await world.sync()
    assert world.access() == (set(), {"ana@example.com"})
    assert world.trash.events == [], "its content is what it was"

    world.mark(OPEN)
    await world.sync()
    assert world.access() == THROUGH_THE_DEAL


async def test_shares_and_the_owner_are_followed(world: _World) -> None:
    world.mark(PRIVATE)
    await world.sync()

    world.share(BO)
    await world.sync()
    assert world.access()[1] == {"ana@example.com", "bo@example.com"}

    del world.org.rows["ContentDocumentLink"][f"{PLAN}-{BO}"]
    world.org.rows["ContentDocument"][PLAN]["OwnerId"] = CY
    world.known(ana=ANA, bo=BO, cy=CY)
    await world.sync()
    assert world.access()[1] == {"cy@example.com"}


async def test_an_owner_pipeshub_gets_to_know_later_reads_it_then(world: _World) -> None:
    world.mark(PRIVATE)
    world.known(bo=BO)
    await world.sync()
    await world.sync()
    assert world.access() == (set(), set())

    world.known(ana=ANA, bo=BO)
    await world.sync()

    assert world.access() == (set(), {"ana@example.com"})


async def test_what_an_earlier_version_opened_is_closed_by_the_first_normal_sync(world: _World) -> None:
    """It asked for no mark, so nothing is remembered about the file."""
    await world.sync()
    world.org.rows["ContentDocument"][PLAN]["SharingPrivacy"] = PRIVATE
    for key in [k for k in world.trash.graph.sync_points if k.endswith("/private_files")]:
        del world.trash.graph.sync_points[key]

    await world.sync()

    assert world.access() == (set(), {"ana@example.com"})


async def test_a_new_version_and_a_full_sync_keep_it_private(world: _World) -> None:
    world.mark(PRIVATE)
    await world.sync()

    version = world.org.rows["ContentVersion"][f"068{PLAN[3:]}"]
    version.update(Checksum="md5-new", SystemModstamp="2999-01-01T00:00:00.000+0000")
    await world.sync()
    assert world.access() == (set(), {"ana@example.com"})

    await world.full_sync()
    assert world.access() == (set(), {"ana@example.com"})

    world.mark(OPEN)
    await world.full_sync()
    assert world.access() == THROUGH_THE_DEAL, "and the grants of its private time are gone"


async def test_the_mark_taken_away_right_after_a_full_sync_opens_it(world: _World) -> None:
    """A full sync clears every checkpoint, and the memory of what is private with them."""
    world.mark(PRIVATE)
    await world.sync()
    await world.full_sync()

    world.mark(OPEN)
    await world.sync()

    assert world.access() == THROUGH_THE_DEAL


async def test_a_reindex_does_not_open_it(world: _World) -> None:
    world.mark(PRIVATE)
    await world.sync()
    [record] = [await world.trash.processor.get_record_by_external_id(CONNECTOR_ID, world.item)]

    await world.connector.reindex_records([record])

    assert world.access() == (set(), {"ana@example.com"})


async def test_the_mark_is_followed_in_a_run_that_could_not_read_everything(world: _World) -> None:
    """Such a run takes out no copy, as what it did not find may still be there."""
    await world.sync()
    world.mark(PRIVATE)
    link = world.org.rows["ContentDocumentLink"].pop(f"{PLAN}-{DEAL}")
    world.org.rows["ContentDocumentLink"][f"{PLAN}-{TASK}"] = {**link, "Id": f"{PLAN}-{TASK}", "LinkedEntityId": TASK}

    copies = await world.connector._file_links("59.0").run(remove=False)
    assert world.trash.where(world.item) == LIVE
    assert not [doc for doc, _ in copies.values() if doc == PLAN[:15]], "off the deal it is not touched"

    world.org.rows["ContentDocumentLink"][f"{PLAN}-{DEAL}"] = link
    copies = await world.connector._file_links("59.0").run(remove=False)
    await world.connector._settle_private_files(copies)
    assert world.access() == (set(), {"ana@example.com"})


async def test_a_file_on_an_account_is_no_exception(world: _World) -> None:
    world.org.add_file("069000000000004AAA", "terms.pdf", ACCOUNT, "Account")
    world.org.rows["ContentDocument"]["069000000000004AAA"].update(OwnerId=BO, SharingPrivacy=PRIVATE)
    world.trash.graph.upsert_node(CollectionNames.RECORD_GROUPS.value, {
        "_key": "account-1", "externalGroupId": ACCOUNT, "groupType": "SALESFORCE_ORG", "connectorId": CONNECTOR_ID,
        "orgId": world.trash.org_id, "groupName": "Acme", "connectorName": "SALESFORCE"})

    await world.sync()

    assert world.access(f"069000000000004AAA-{ACCOUNT}") == (set(), {"bo@example.com"})
