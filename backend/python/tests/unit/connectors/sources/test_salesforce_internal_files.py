"""Salesforce shows a file for internal users only to no external user, also to none who may see the record it is on. Here a
copy is open to all who read its record, so such a file is hidden while an external user has an account.

The org and the steps are those of ``test_salesforce_files_on_records.py``, and the access step is real too: everybody
here may open every record in Salesforce, also Pat, the external user.
"""

from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.core.base.data_processor.source_accounts import (
    BUCKETS,
    source_accounts_key,
)
from app.connectors.core.sync.run_context import (
    reset_run_sync_id,
    set_run_sync_id,
)
from app.connectors.sources.salesforce.eligibility import (
    FROZEN_USERS_SOQL,
    READER_USER_TYPES,
    SalesforceEligibility,
)
from app.connectors.sources.salesforce.sync_notices import INTERNAL_FILES_HIDDEN
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.trash_store import LIVE, TRASH, TrashStore
from tests.unit.connectors.sources.test_salesforce_files_follow_their_record import (
    ACME,
    CASE,
    FILES,
    GLOBEX,
)
from tests.unit.connectors.sources.test_salesforce_files_on_records import (
    MINUTES,
    NEW_DEAL,
    PARTNER,
    PAT,
    REPORT,
    _by_id,
    _World,
    staged,
)
from tests.unit.connectors.sources.test_salesforce_private_files import (
    ANA,
    BO,
    CONNECTOR_ID,
    CY,
    OPEN,
    PRIVATE,
)
from tests.unit.connectors.sources.test_salesforce_restored_items import (
    DEAL,
    EMAIL,
    PLAN,
    TASK,
    _now,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.models.entities import AppUser

STAFF = {"ana@example.com", "bo@example.com", "cy@example.com"}
EVERYBODY = {*STAFF, PAT}
WHO_IS_EXTERNAL = "User WHERE Id IN"
WHO_CAN_SIGN_IN = "User WHERE IsActive = true"      # without an answer the access step writes nothing
# An employee who has a partner user too (PARTNER), with the same address: in Salesforce two users, and here one person.
EVE, BOTH = "005000000000004AAA", "eve@example.com"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    world = staged(monkeypatch)
    world.with_access()
    return world


def _hidden(sent: list[dict[str, Any]]) -> int:
    return sum(INTERNAL_FILES_HIDDEN in notice["message"] for notice in sent)


# Each stages one way for such a file to get here, and answers its copy and a file on the same record that is for all.

async def _with_a_new_deal(world: _World) -> tuple[str, str]:
    world.add_deal()
    world.org.attach(PLAN, "Opportunity", NEW_DEAL, external=True)
    return world.somebody_adds(REPORT, "Opportunity", NEW_DEAL), f"{PLAN}-{NEW_DEAL}"


async def _with_a_deal_that_moves(world: _World) -> tuple[str, str]:
    item = world.somebody_adds(REPORT, "Opportunity", DEAL)
    await world.sync()
    world.put_under(GLOBEX, "Opportunity", DEAL)
    return item, world.item


async def _with_a_deal_that_is_restored(world: _World) -> tuple[str, str]:
    item = world.somebody_adds(REPORT, "Opportunity", DEAL)
    await world.sync()
    world.delete(DEAL)
    await world.sync()
    assert world.where(DEAL, world.item) == [TRASH] * 2
    world.restore(DEAL)
    return item, world.item


async def _with_a_case_that_moves_where_it_is_open(world: _World) -> tuple[str, str]:
    item = world.somebody_adds(REPORT, "Opportunity", DEAL)
    world.org.attach(REPORT, "Case", CASE, external=True)
    await world.sync()
    world.put_under(GLOBEX, "Case", CASE)
    return item, world.item


async def _by_its_date(world: _World) -> tuple[str, str]:
    world.org.upload(REPORT, "report", by=ANA)
    world.org.attach(REPORT, "Opportunity", DEAL)
    world.org.new_version(REPORT)
    return f"{REPORT}-{DEAL}", world.item


async def _by_its_date_as_all_files_are_listed(world: _World) -> tuple[str, str]:
    item = world.somebody_adds(REPORT, "Opportunity", DEAL)
    world.org.theirs.clear()
    world.org.new_version(REPORT)
    return item, world.item


async def _on_an_account(world: _World) -> tuple[str, str]:
    world.org.attach(PLAN, "Account", ACME, external=True)
    return world.somebody_adds(REPORT, "Account", ACME), f"{PLAN}-{ACME}"


async def _with_an_email(world: _World) -> tuple[str, str]:
    world.org.add("EmailMessage", EMAIL, ActivityId=TASK)
    world.somebody_adds(REPORT, "EmailMessage", EMAIL)
    return f"{REPORT}-{TASK}", world.task_file


WAYS = [_with_a_new_deal, _with_a_deal_that_moves, _with_a_deal_that_is_restored, _with_a_case_that_moves_where_it_is_open,
        _by_its_date, _by_its_date_as_all_files_are_listed, _on_an_account, _with_an_email]


class TestWhileAnExternalUserHasAnAccount:
    @pytest.mark.parametrize("way", WAYS, ids=lambda way: way.__name__.strip("_").replace("_", " "))
    async def test_nobody_opens_it_however_it_gets_here(
        self, world: _World, way: Callable[[_World], Awaitable[tuple[str, str]]],
    ) -> None:
        world.partner()
        await world.sync()
        sent = world.notices()
        item, for_all = await way(world)
        world.watch(REPORT)

        for sync in (world.sync, world.sync, world.full_sync, world.sync):
            await sync()
            assert world.opens(item) == set()
            assert world.opens(for_all) == EVERYBODY
        assert PAT not in set().union(*(readers for document, readers in world.opened if document == item))
        assert _hidden(sent) == 1

    @pytest.mark.parametrize("user_type", READER_USER_TYPES[1:])
    async def test_of_whatever_type(self, world: _World, user_type: str) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        assert world.opens(item) == STAFF

        world.partner(user_type)
        await world.sync()

        assert (world.opens(item), world.opens(world.item)) == (set(), EVERYBODY)

    async def test_or_nobody_salesforce_knows(self, world: _World) -> None:
        """The connected user need not see every external user."""
        world.partner()
        del world.org.rows["User"][PARTNER]
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.org.theirs.clear()

        for sync in (world.sync, world.sync, world.full_sync):
            await sync()
            assert (world.opens(item), world.opens(world.item)) == (set(), STAFF)

    async def test_one_without_an_account_hides_nothing(self, world: _World) -> None:
        """Each user of a portal is linked, in PipesHub or not."""
        world.partner(joined=False)
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        sent = world.notices()

        for sync in (world.sync, world.sync, world.full_sync):
            await sync()
            assert (world.opens(item), world.opens(DEAL)) == (STAFF, STAFF)
        assert not _hidden(sent)

    async def test_a_new_one_nobody_could_open_is_not_read_at_all(self, world: _World) -> None:
        world.partner()
        await world.sync()
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.org.queries.clear()
        for sync in (world.sync, world.full_sync):
            await sync()
            assert world.copies(REPORT) == set()
        assert _by_id(world.org) == []

        world.leaves()
        for _ in range(2):
            await world.sync()

        assert world.opens(item) == STAFF
        assert world.trash.indexed_again(item)

    async def test_also_where_nobody_else_has_an_account(self, world: _World) -> None:
        for email in STAFF:
            world.leaves(email)
        world.partner()
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)

        await world.sync()

        assert (world.opens(item), PAT in world.opens(DEAL)) == (set(), True)

    async def test_it_stays_closed_when_it_moves_with_its_record(self, world: _World) -> None:
        """Salesforce refuses the files in that sync: the deal takes along what is stored."""
        world.partner()
        item, for_all = await _by_its_date(world)
        await world.sync()
        assert world.where(item) == [LIVE]

        world.put_under(ACME, "Opportunity", DEAL)
        await world.sync_without(FILES)

        assert world.trash.row(item)["externalGroupId"] == ACME
        assert (world.opens(item), world.opens(for_all)) == (set(), EVERYBODY)


async def test_who_counts_as_external(world: _World) -> None:
    """One question for all that Salesforce shows to internal users only, and one about the addresses of the others."""
    kinds = {f"005{n:0>12}ABC": kind for n, kind in enumerate([*READER_USER_TYPES, "CsnOnly", "of a later release", None])}
    for user, kind in kinds.items():
        world.org.add("User", user, UserType=kind, Email=f"O'{user}@Example.com", IsActive=True)
    people = {(user, f"o'{user}@example.com".lower()) for user in kinds} | {
        (PARTNER, PAT), (EVE, BOTH), ("creator_somebody", "sam@example.com")}
    two, employee = "005000000000800ABC", "005000000000900ABC"
    for user, kind in ((two, "PowerPartner"), (employee, "Standard")):
        world.org.add("User", user, UserType=kind, Email="Two\\O'Neil@Example.com", IsActive=True)
    people.add((two, "two\\o'neil@example.com"))
    employees = {EVE}

    async def rows(soql: str) -> AsyncIterator[list[dict[str, Any]]]:
        yield (await world.org.soql_query("59.0", soql)).data["records"]

    external = await SalesforceEligibility(rows, MagicMock()).external_user_ids(people, lambda _user: True, employees)

    assert external == {PARTNER, *(user for user, kind in kinds.items() if kind != "Standard")}, "Pat and Eve have no row"
    assert employees == {EVE, *(user for user, kind in kinds.items() if kind == "Standard")}
    by_id, by_address = world.org.queries
    assert "creator_somebody" not in by_id
    assert "sam@example.com" not in by_address


class TestOneAddressOfTwoUsers:
    """Salesforce lets several users have one address. Here they are one person, who reads what an employee's user may open, and
    while there is none, what the others may."""

    @staticmethod
    def staged(world: _World, *, linked_to: str = "the employee") -> str:
        world.trash.add_user(BOTH)
        users = [(EVE, "Standard"), (PARTNER, "PowerPartner")]
        for user in users[::-1] if linked_to == "the employee" else users:
            world.user(*user, BOTH)
        return world.somebody_adds(REPORT, "Opportunity", DEAL)

    @pytest.mark.parametrize("off", ["switched off", "frozen"])
    async def test_it_is_closed_once_the_employee_cannot_sign_in(self, world: _World, off: str) -> None:
        item = self.staged(world)
        await world.sync()
        assert world.opens(item) == {*STAFF, BOTH}
        sent = world.notices()

        world.cannot_sign_in(EVE, off)
        later = world.somebody_adds(MINUTES, "Opportunity", DEAL)
        for sync in (world.sync, world.sync, world.full_sync, world.sync):
            await sync()
            assert [world.opens(file) for file in (item, later)] == [set()] * 2
            assert world.opens(DEAL) == {*STAFF, BOTH}
        assert _hidden(sent) == 1

    @pytest.mark.parametrize("linked_to", ["the employee", "the partner"])
    async def test_what_only_the_partner_opens_is_closed_to_them(self, world: _World, linked_to: str) -> None:
        item = self.staged(world, linked_to=linked_to)
        world.org.shut = {(EVE, DEAL)}

        for sync in (world.sync, world.sync, world.full_sync):
            await sync()
            assert world.opens(item) == world.opens(DEAL) == STAFF
            assert world.opens(CASE) == {*STAFF, BOTH}

    @pytest.mark.parametrize("linked_to", ["the employee", "the partner"])
    async def test_an_employee_hides_nothing(self, world: _World, linked_to: str) -> None:
        item = self.staged(world, linked_to=linked_to)
        sent = world.notices()

        for sync in (world.sync, world.sync, world.full_sync):
            await sync()
            assert world.opens(item) == {*STAFF, BOTH}
        assert not _hidden(sent)

    async def test_an_employee_gets_a_partner_user_too(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        """An admin tries out the portal, say. The next sync lists the new user alone."""
        _with_the_user_step(world, monkeypatch)
        world.trash.add_user(BOTH)
        world.user(EVE, "Standard", BOTH)
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        sent = world.notices()

        world.org.add("User", PARTNER, UserType="PowerPartner", Email=BOTH, IsActive=True, LastModifiedDate=_now())
        for sync in (world.sync, world.sync, world.full_sync, world.sync):
            await sync()
            assert world.opens(item) == world.opens(DEAL) == {*STAFF, BOTH}
        assert world.trash.graph.collections["appUsers"][BOTH]["userId"] == PARTNER
        assert not _hidden(sent)

    async def test_the_employee_gets_another_address_and_the_partner_keeps_this_one(self, world: _World) -> None:
        item = self.staged(world)
        await world.sync()

        world.user(EVE, "Standard", "evelyn@example.com")
        for sync in (world.sync, world.full_sync, world.sync):
            await sync()
            assert (world.opens(item), world.opens(DEAL)) == (set(), {*STAFF, BOTH, "evelyn@example.com"})

    @pytest.mark.parametrize("linked_to", ["the employee", "the partner"])
    async def test_nobody_says_who_is_frozen(
        self, world: _World, monkeypatch: pytest.MonkeyPatch, linked_to: str,
    ) -> None:
        """Then it is who was when Salesforce last said it, also in a full sync."""
        _with_the_user_step(world, monkeypatch)
        item = self.staged(world, linked_to=linked_to)
        await world.sync()
        link = world.trash.graph.collections["appUsers"][BOTH]
        assert link["userId"] == (EVE if linked_to == "the employee" else PARTNER)
        sent = world.notices()

        world.org.denied = {"UserLogin"}
        for sync in (world.sync, world.full_sync):
            await sync()
            assert world.opens(item) == world.opens(DEAL) == {*STAFF, BOTH}
        assert not _hidden(sent)

        world.org.denied = set()
        world.cannot_sign_in(EVE, "frozen")
        await world.sync()
        world.org.denied = {"UserLogin"}
        for sync in (world.sync, world.full_sync, world.sync):
            await sync()
            assert world.opens(item) == set()
        assert _hidden(sent)

    async def test_who_cannot_sign_in_is_asked_for_once(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        """By the user step, and then by the access step for the state of then."""
        _with_the_user_step(world, monkeypatch)
        item = self.staged(world)
        await world.sync()
        assert world.opens(item) == {*STAFF, BOTH}

        world.cannot_sign_in(EVE, "frozen")
        world.org.queries.clear()
        await world.sync()

        assert (world.opens(item), world.opens(DEAL)) == (set(), {*STAFF, BOTH})
        assert world.org.queries.count(FROZEN_USERS_SOQL) == 2

    async def test_an_address_that_changed_hands(self, world: _World) -> None:
        """Only the user who holds it now is given access (source_accounts.py), so only that one counts."""
        item = self.staged(world, linked_to="the partner")
        world.trash.processor.config_service = InMemoryConfigService()
        for bucket in range(BUCKETS):
            await world.trash.processor.config_service.set_config(
                source_accounts_key(CONNECTOR_ID, bucket), {"reused": {BOTH: PARTNER}})

        for sync in (world.sync, world.sync, world.full_sync):
            await sync()
            assert (world.opens(item), world.opens(DEAL)) == (set(), {*STAFF, BOTH})


def _with_the_user_step(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The real one, in syncs with an id each, as the platform runs them: who holds an address is judged by what one lists."""
    run_sync = world.connector.run_sync

    async def run() -> None:
        token = set_run_sync_id(str(uuid4()))
        try:
            await run_sync()
        finally:
            reset_run_sync_id(token)

    async def link(_store: TrashStore, users: list[AppUser], _org_id: str) -> None:
        for user in users:
            world.link(user.source_user_id, user.email)

    async def withdraw(connector_id: str, users: list[AppUser], *, drop_grants: bool) -> bool:
        for user in users:
            world.trash.graph.delete_node("appUsers", user.email)
        return await withdraw_access(connector_id, users, drop_grants=drop_grants)

    world.connector.run_sync = run
    monkeypatch.setattr(TrashStore, "batch_upsert_app_users", link)
    withdraw_access = world.trash.processor.withdraw_app_user_access
    world.trash.processor.withdraw_app_user_access = withdraw
    world.trash.processor.config_service = InMemoryConfigService()
    del world.connector._sync_user_list


class TestEmployeesWhoHideNothing:
    """Nobody has the address of each any more, so they open nothing. Here they are still linked, to an employee's user."""

    async def test_one_with_another_address_now(self, world: _World) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()

        world.user(BO, "Standard", "robert@example.com")
        for sync in (world.sync, world.full_sync, world.sync):
            await sync()
            assert world.opens(item) == {*STAFF, "robert@example.com"} - {"bo@example.com"}

    async def test_one_who_is_switched_off_while_a_sync_runs(self, world: _World) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.org.meanwhile = [("FROM ContentVersion", lambda: world.cannot_sign_in(BO))]

        await world.sync()

        assert world.org.meanwhile == []
        assert world.opens(item) == STAFF - {"bo@example.com"}

    async def test_one_the_connected_user_does_not_see_any_more(self, world: _World) -> None:
        """A user never changes its type. What became of them, nobody says."""
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        sent = world.notices()

        world.org.unseen = {BO}
        for sync in (world.sync, world.full_sync, world.sync):
            await sync()
            assert world.opens(item) == world.opens(DEAL) == STAFF - {"bo@example.com"}
        assert not _hidden(sent)

    async def test_but_not_one_it_never_saw(self, world: _World) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.org.unseen = {BO}
        sent = world.notices()

        for sync in (world.sync, world.full_sync):
            await sync()
            assert (world.opens(item), world.opens(DEAL)) == (set(), STAFF - {"bo@example.com"})
        assert _hidden(sent) == 1

        world.org.unseen = set()
        for _ in range(2):
            await world.sync()
        assert world.opens(item) == STAFF

    async def test_but_another_user_has_the_address(self, world: _World) -> None:
        """That one decides: it is who opens things here now."""
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()

        world.org.unseen = {BO}
        world.org.add("User", PARTNER, UserType="PowerPartner", Email="bo@example.com", IsActive=True)
        for sync in (world.sync, world.full_sync):
            await sync()
            assert (world.opens(item), world.opens(DEAL)) == (set(), STAFF)

    async def test_one_who_is_no_user_of_salesforce(self, world: _World) -> None:
        world.trash.add_user("sam@example.com")
        world.link("creator_somebody", "sam@example.com")
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)

        await world.sync()

        assert world.opens(item) == STAFF


class TestStoredBefore:
    @pytest.mark.parametrize("closes", ["a sync", "a full sync"])
    @pytest.mark.parametrize("not_for_all", ["InternalUsers", "SharedUsers", None])
    async def test_it_follows_its_link(self, world: _World, not_for_all: str | None, closes: str) -> None:
        """No date in Salesforce moves with that."""
        world.partner()
        item = world.somebody_adds(REPORT, "Opportunity", DEAL, external=True)
        await world.sync()
        assert world.opens(item) == EVERYBODY
        world.trash.settle()
        link = world.org.rows["ContentDocumentLink"][item]

        for _ in range(2):
            link["Visibility"] = not_for_all
            await (world.sync if closes == "a sync" else world.full_sync)()
            assert (world.opens(item), world.opens(world.item)) == (set(), EVERYBODY)

            link["Visibility"] = "AllUsers"
            await world.sync()
            assert (world.opens(item), world.opens(world.item)) == (EVERYBODY, EVERYBODY)
        assert item not in world.sent_for_indexing()

    @pytest.mark.parametrize("by", [ANA, BO], ids=["the admin's", "somebody else's"])
    async def test_an_external_user_joins_and_leaves(self, world: _World, by: str) -> None:
        world.partner(joined=False)
        world.org.upload(REPORT, "report", by=by)
        for sobject, record in (("Opportunity", DEAL), ("Account", ACME)):
            world.org.attach(REPORT, sobject, record)
        items = f"{REPORT}-{DEAL}", f"{REPORT}-{ACME}"
        await world.sync()
        world.trash.settle()
        sent = world.notices()

        world.joins()
        for sync in (world.sync, world.full_sync, world.sync):
            await sync()
            assert [world.opens(item) for item in items] == [set()] * 2
            assert world.opens(world.item) == EVERYBODY
        assert _hidden(sent) == 1

        world.leaves()
        await world.sync()
        assert world.opens(DEAL) == STAFF
        await world.sync()
        assert [world.opens(item) for item in items] == [STAFF] * 2
        assert not set(items) & world.sent_for_indexing(), "what was stored is not read again"

    @pytest.mark.parametrize("by", [ANA, BO], ids=["the admin's", "somebody else's"])
    async def test_it_gets_a_new_version(self, world: _World, by: str) -> None:
        world.partner(joined=False)
        world.org.upload(REPORT, "report", by=by)
        world.org.attach(REPORT, "Opportunity", DEAL)
        item = f"{REPORT}-{DEAL}"
        await world.sync()
        world.joins()

        new = world.org.new_version(REPORT)
        await world.sync()

        assert world.trash.row(item)["externalRevisionId"] == new
        assert (world.opens(item), world.opens(world.item)) == (set(), EVERYBODY)

    @pytest.mark.parametrize("change", ["attached", "a new version", "a new name"])
    @pytest.mark.parametrize("by", [ANA, BO], ids=["the admin's", "somebody else's"])
    async def test_its_link_changes_while_a_sync_runs(self, world: _World, by: str, change: str) -> None:
        """The first answer about it in that sync says that it is for all, and a later one that it is not."""
        world.partner()
        world.org.upload(REPORT, "report", by=by)
        item = f"{REPORT}-{DEAL}"
        if change != "attached":
            world.org.attach(REPORT, "Opportunity", DEAL, external=True)
        await world.sync()
        if change == "attached":
            world.org.attach(REPORT, "Opportunity", DEAL, external=True)
        elif change == "a new version":
            world.org.new_version(REPORT)
        else:
            world.rename(REPORT, "Offer 2027")
        first_asked = "ContentDocumentId" if (by, change) == (ANA, "a new version") else "LinkedEntityId"
        world.org.meanwhile = [(f"FROM ContentDocumentLink WHERE {first_asked} IN",
                                lambda: world.org.rows["ContentDocumentLink"][item].update(Visibility="InternalUsers"))]

        await world.sync()

        assert world.org.meanwhile == []
        assert (world.opens(item), world.opens(world.item)) == (set(), EVERYBODY)

    async def test_a_reindex_does_not_open_what_a_sync_closes_meanwhile(self, world: _World) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        record = await world.trash.processor.get_record_by_external_id(CONNECTOR_ID, item)
        look_up = world.trash.processor.get_record_by_external_id
        synced = []

        async def meanwhile(connector_id: str, external_id: str) -> object:
            """The reindex looks for the record the file is on, and Pat joins."""
            if external_id == DEAL and not synced:
                synced.append(DEAL)
                world.partner()
                await world.sync()
            return await look_up(connector_id, external_id)

        world.trash.processor.get_record_by_external_id = meanwhile
        await world.connector.reindex_records([record])

        assert synced
        assert (world.opens(item), world.opens(DEAL)) == (set(), EVERYBODY)

    async def test_it_comes_back_in_the_filter(self, world: _World) -> None:
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        world.only_changed_since_2025()
        await world.full_sync()
        assert world.there(DEAL, item) == [False] * 2
        world.partner()

        world.change("Opportunity", DEAL, Name="Bigger deal")
        await world.sync()

        assert world.there(DEAL, item) == [True] * 2
        assert (world.opens(item), world.opens(world.item)) == (set(), EVERYBODY)

    async def test_what_salesforce_says_nothing_about_counts_as_such_a_file(self, world: _World) -> None:
        """The connected user does not see its deal any more, nor whom it is for."""
        world.org.names_by_file = False
        world.partner(joined=False)
        item = world.somebody_adds(REPORT, "Opportunity", DEAL, external=True)
        await world.sync()
        world.org.unseen = {DEAL}
        await world.sync()
        assert world.access(item) == ({DEAL}, set())

        world.joins()
        for sync in (world.sync, world.sync):
            await sync()
            assert world.where(item) == [LIVE]
            assert world.access(item) == (set(), set())

        world.org.unseen = set()
        await world.sync()
        assert world.opens(item) == EVERYBODY

    async def test_nor_is_it_open_after_a_full_sync(self, world: _World) -> None:
        """That one writes no file of an email it is not shown, and the file stays as it was."""
        world.partner()
        world.org.add("EmailMessage", EMAIL, ActivityId=TASK)
        world.org.upload(REPORT, "report", by=BO)
        world.org.attach(REPORT, "EmailMessage", EMAIL, external=True)
        item = f"{REPORT}-{TASK}"
        await world.sync()
        assert world.opens(item) == EVERYBODY

        world.org.denied = {"EmailMessage"}
        for sync in (world.full_sync, world.sync):
            await sync()
            assert world.where(item) == [LIVE]
            assert (world.opens(item), world.opens(world.task_file)) == (set(), EVERYBODY)

    @pytest.mark.parametrize("not_for_all", ["InternalUsers", None])
    @pytest.mark.parametrize(("sobject", "record", "filed_under"), [("Opportunity", DEAL, DEAL), ("EmailMessage", EMAIL, TASK)],
                             ids=["on a deal", "on an email"])
    async def test_the_files_answer_where_the_records_do_not(
        self, world: _World, sobject: str, record: str, filed_under: str, not_for_all: str | None,
    ) -> None:
        world.partner()
        world.org.add("EmailMessage", EMAIL, ActivityId=TASK)
        link = world.somebody_adds(REPORT, sobject, record, external=True)
        item = f"{REPORT}-{filed_under}"
        await world.sync()
        assert world.opens(item) == EVERYBODY

        world.org.rows["ContentDocumentLink"][link]["Visibility"] = not_for_all
        await world.sync_without("ContentDocumentLink WHERE LinkedEntityId")

        assert (world.opens(item), world.opens(world.item)) == (set(), EVERYBODY)


class TestEachLinkByItself:
    @pytest.mark.parametrize("by", [ANA, BO], ids=["the admin's", "somebody else's"])
    async def test_it_is_open_on_the_record_where_it_is_for_all(self, world: _World, by: str) -> None:
        world.partner(joined=False)
        world.org.upload(REPORT, "report", by=by)
        for sobject, record in (("Opportunity", DEAL), ("Case", CASE)):
            world.org.attach(REPORT, sobject, record, external=record == CASE)
        on_deal, on_case = f"{REPORT}-{DEAL}", f"{REPORT}-{CASE}"
        await world.sync()

        world.joins()
        for sync in (world.sync, world.full_sync, world.sync):
            await sync()
            assert (world.opens(on_deal), world.opens(on_case)) == (set(), EVERYBODY)

        for item, visibility in ((on_deal, "AllUsers"), (on_case, "InternalUsers")):
            world.org.rows["ContentDocumentLink"][item]["Visibility"] = visibility
        await world.sync()
        assert (world.opens(on_deal), world.opens(on_case)) == (EVERYBODY, set())

    @pytest.mark.parametrize("by_file", [True, False], ids=["by its file", "by its records only"])
    @pytest.mark.parametrize("stored", [True, False], ids=["stored", "new"])
    @pytest.mark.parametrize("internal", ["Task", "EmailMessage"])
    async def test_one_is_enough_on_an_email_and_its_task(
        self, world: _World, internal: str, *, stored: bool, by_file: bool,
    ) -> None:
        """Both make one copy."""
        world.org.names_by_file = by_file
        world.partner(joined=not stored)
        world.org.add("EmailMessage", EMAIL, ActivityId=TASK)
        world.org.upload(REPORT, "report", by=BO)
        for sobject, record in (("Task", TASK), ("EmailMessage", EMAIL)):
            world.org.attach(REPORT, sobject, record, external=sobject != internal)
        item = f"{REPORT}-{TASK}"
        if stored:
            await world.sync()
            assert world.opens(item) == STAFF
            world.joins()

        for sync in (world.sync, world.full_sync, world.sync):
            await sync()
            assert (world.opens(item), world.opens(world.task_file)) == (set(), EVERYBODY)

    async def test_a_private_one_keeps_its_own_readers(self, world: _World) -> None:
        world.partner()
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.mark(PRIVATE, REPORT)
        world.share(CY, REPORT)
        for sync in (world.sync, world.sync, world.full_sync):
            await sync()
            assert world.opens(item) == {"bo@example.com", "cy@example.com"}

        world.mark(OPEN, REPORT)
        await world.sync()
        assert world.opens(item) == set()

        world.leaves()
        for _ in range(2):
            await world.sync()
        assert world.opens(item) == STAFF


class TestWithoutExternalUsers:
    async def test_nothing_is_written_and_little_is_asked(self, world: _World) -> None:
        sent = world.notices()
        world.org.rows["User"][BO]["Email"] = "Bo@Example.com"
        await world.sync()
        assert world.org.asked("User", "Id") == [], "who is external matters only with such a file"
        items = world.somebody_adds(REPORT, "Opportunity", DEAL), world.somebody_adds(MINUTES, "Case", CASE)
        await world.sync()
        world.trash.settle()
        world.org.queries.clear()
        processor = world.trash.processor
        processor.on_updated_record_permissions = AsyncMock(wraps=processor.on_updated_record_permissions)

        [note] = [point for key, point in world.trash.graph.sync_points.items() if key.endswith("/external_access")]
        assert note["employees"] == [ANA, BO, CY]
        assert "held" not in note
        points = world.connector.records_sync_point
        points.update_sync_point = AsyncMock(wraps=points.update_sync_point)

        for _ in range(2):
            await world.sync()

        assert [world.opens(item) for item in items] == [STAFF] * 2
        assert not {*items, world.item} & set(world.trash.written)
        processor.on_updated_record_permissions.assert_not_awaited()
        assert "external_access" not in [call.args[0] for call in points.update_sync_point.await_args_list]
        assert len(world.org.asked("User", "Id")) == 2, "once a sync"
        assert world.org.asked("User", "Email") == [], "the first answer says it of all"
        assert not _hidden(sent)
        world.org.queries.clear()
        assert await world.connector._external_people("59.0") == set()
        assert world.org.queries == [], "nor again in the same sync"

        world.trash.graph.delete_node("appUsers", "cy@example.com")
        await world.sync()
        [note] = [point for key, point in world.trash.graph.sync_points.items() if key.endswith("/external_access")]
        assert note["employees"] == [ANA, BO], "nobody who is not linked any more"

    async def test_five_hundred_people_are_asked_about_at_once(self, world: _World) -> None:
        world.known(**{f"n{n}": f"005{n:012d}ABC" for n in range(998)})      # with Ana, Bo and Cy they are 1,001
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.connector._sync_permissions_edges = AsyncMock()

        await world.sync()

        assert [q.count("','") + 1 for q in world.org.asked("User", "Id")] == [500, 500, 1]
        assert world.access(item) == ({DEAL}, set())

    @pytest.mark.parametrize("had_one", [False, True], ids=["never", "not any more"])
    async def test_without_a_licence_key_only_one_person_reads_and_nobody_is_asked_about(
        self, world: _World, *, had_one: bool,
    ) -> None:
        world.partner()
        if had_one:
            await world.sync()
        world.trash.processor.skips_permission_writes = AsyncMock(return_value=True)
        items = [world.somebody_adds(REPORT, "Opportunity", DEAL), world.somebody_adds(MINUTES, "Opportunity", DEAL), world.item]
        world.mark(PRIVATE, MINUTES)
        sent = world.notices()

        for sync in (world.sync, world.sync, world.full_sync, world.sync):
            world.org.queries.clear()
            await sync()
            assert world.there(*items) == [True] * 3
            assert world.org.asked("User", "Id") == []
        assert world.org.asked("ContentDocumentLink", "ContentDocumentId") == [], "nor who a private file is shared with"
        assert not _hidden(sent)


class TestWhoIsLetIn:
    """An external user gets access to records only once the files for internal users only are closed."""

    async def test_in_the_sync_that_closes_them_and_after_that(self, world: _World) -> None:
        world.partner(joined=False)
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        assert (world.opens(item), world.opens(DEAL)) == (STAFF, STAFF)
        world.watch(REPORT)

        world.joins()
        await world.sync()

        assert (world.opens(item), world.opens(DEAL)) == (set(), EVERYBODY)
        assert world.opened
        assert PAT not in set().union(*(readers for _, readers in world.opened))

    @pytest.mark.parametrize("trouble", ["an outage", "half an answer", "an outage about who is external",
                                         "files are refused"])
    async def test_not_while_they_could_not_be_closed(self, world: _World, trouble: str) -> None:
        world.partner(joined=False)
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        for sobject, record in (("Opportunity", DEAL), ("Case", CASE)):
            world.somebody_adds(MINUTES, sobject, record)
        for _ in range(2):
            await world.sync()
        world.org.take_off(MINUTES, DEAL)      # so the links of the files are asked for too
        world.joins()
        world.add_deal()
        world.watch(REPORT)

        if trouble == "half an answer":
            await world.cut_sync("ContentDocumentLink", "ContentDocumentId")
        elif trouble == "files are refused":
            world.org.denied = {"ContentDocumentLink"}
            with suppress(IncompleteSyncError):      # whether that counts as a failure is not the point here
                await world.connector.run_sync()
            world.org.denied = set()
        else:
            await world.sync_without("ContentDocumentLink WHERE ContentDocumentId" if trouble == "an outage" else WHO_IS_EXTERNAL)
        assert [world.opens(record) for record in (DEAL, NEW_DEAL, item)] == [STAFF] * 3

        await world.sync()
        assert [world.opens(record) for record in (DEAL, NEW_DEAL, item)] == [EVERYBODY, EVERYBODY, set()]
        assert PAT not in set().union(*(readers for _, readers in world.opened))

    async def test_who_is_in_already_stays_in_meanwhile(self, world: _World) -> None:
        world.partner()
        world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.org.theirs.clear()
        await world.sync()
        assert world.opens(DEAL) == EVERYBODY
        world.add_deal()

        await world.sync_without(WHO_IS_EXTERNAL)
        assert (world.opens(DEAL), world.opens(NEW_DEAL)) == (EVERYBODY, STAFF)

        await world.sync()
        assert (world.opens(DEAL), world.opens(NEW_DEAL)) == (EVERYBODY, EVERYBODY)

    async def test_who_joins_while_a_sync_runs_waits_for_the_next(self, world: _World) -> None:
        world.partner(joined=False)
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        world.org.meanwhile = [(WHO_IS_EXTERNAL, world.joins)]

        await world.sync()
        assert world.org.meanwhile == []
        assert (world.opens(item), world.opens(DEAL)) == (STAFF, STAFF)

        await world.sync()
        assert (world.opens(item), world.opens(DEAL)) == (set(), EVERYBODY)

    @pytest.mark.parametrize("by", [ANA, BO], ids=["the admin's", "somebody else's"])
    async def test_by_the_first_sync(self, world: _World, by: str) -> None:
        world.partner()
        world.org.upload(REPORT, "report", by=by)
        world.org.attach(REPORT, "Opportunity", DEAL)
        world.watch(REPORT)

        await world.sync()

        assert world.opens(f"{REPORT}-{DEAL}") == set()
        assert world.opens(world.item) == world.opens(DEAL) == EVERYBODY
        assert PAT not in set().union(*(readers for _, readers in world.opened))

    async def test_a_full_sync_lets_nobody_in_while_it_leaves_one_open(self, world: _World) -> None:
        """What it does not write again is taken out once it has ended."""
        world.partner(joined=False)
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        world.org.take_off(REPORT, DEAL)
        world.joins()
        world.watch(REPORT)

        await world.full_sync()
        assert (world.there(item), world.opens(DEAL)) == ([False], STAFF)

        await world.sync()
        assert world.opens(DEAL) == EVERYBODY
        assert PAT not in set().union(*(readers for _, readers in world.opened))

    async def test_at_once_where_there_is_no_such_file(self, world: _World) -> None:
        world.partner(joined=False)
        world.somebody_adds(REPORT, "Opportunity", DEAL, external=True)
        await world.sync()
        world.org.queries.clear()

        world.joins()
        await world.sync()

        assert world.opens(DEAL) == world.opens(f"{REPORT}-{DEAL}") == EVERYBODY
        assert world.org.asked("User", "Id") == []

    async def test_an_employee_who_is_an_external_user_too_does_not_wait(self, world: _World) -> None:
        world.user(PARTNER, "PowerPartner", "ana@example.com")
        world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.add_deal()

        await world.sync_without(WHO_IS_EXTERNAL)

        assert world.opens(NEW_DEAL) == STAFF


class TestWhoLeaves:
    """What they hold goes with the next access step that runs to its end. Until then an account that comes back has it still, so
    the files stay closed as long."""

    @staticmethod
    async def staged(world: _World) -> str:
        """The file is stored, and Pat holds access to its deal."""
        world.partner(joined=False)
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        await world.sync()
        world.joins()
        await world.sync()
        assert (world.opens(item), world.opens(DEAL)) == (set(), EVERYBODY)
        return item

    @pytest.mark.parametrize("first", ["a sync", "a full sync"])
    @pytest.mark.parametrize("switched_off", [True, False], ids=["switched off", "removed"])
    async def test_the_second_sync_opens_the_files(self, world: _World, first: str, *, switched_off: bool) -> None:
        item = await self.staged(world)
        sent = world.notices()

        world.leaves(switched_off=switched_off)
        await (world.sync if first == "a sync" else world.full_sync)()
        assert (world.opens(item), world.opens(DEAL)) == (set(), STAFF)
        await world.sync()
        assert (world.opens(item), world.opens(DEAL)) == (STAFF, STAFF)
        assert not _hidden(sent)

        world.joins()
        assert PAT not in world.opens(item)
        await world.sync()
        assert (world.opens(item), world.opens(DEAL)) == (set(), EVERYBODY)

    async def test_it_goes_too_where_no_file_is_for_internal_users_only(self, world: _World) -> None:
        """Then nobody is asked who is external."""
        world.partner()
        await world.sync()
        assert world.opens(DEAL) == EVERYBODY

        world.leaves(switched_off=True)
        await world.sync()
        assert world.connector._external is None
        assert world.opens(DEAL) == STAFF

    async def test_and_comes_back_before_it_was_taken(self, world: _World) -> None:
        item = await self.staged(world)
        world.leaves()
        world.org.refused = {WHO_CAN_SIGN_IN}
        for _ in range(2):
            with pytest.raises(HTTPException):
                await world.connector.run_sync()
        world.org.refused = set()
        world.joins()
        assert (world.opens(item), world.opens(DEAL)) == (set(), EVERYBODY)

        await world.sync()
        assert (world.opens(item), world.opens(DEAL)) == (set(), EVERYBODY)

    async def test_and_comes_back_after_a_full_sync_that_did_not_take_it(self, world: _World) -> None:
        """While they were here no file was for internal users only, so nobody was asked who is external."""
        world.partner()
        await world.sync()
        assert world.opens(DEAL) == EVERYBODY
        world.leaves()
        item = world.somebody_adds(REPORT, "Opportunity", DEAL)
        world.org.refused = {WHO_CAN_SIGN_IN}
        with pytest.raises(HTTPException):
            await world.full_sync()
        world.org.refused = set()

        world.joins()
        assert (world.opens(item), world.opens(DEAL)) == (set(), EVERYBODY)
        await world.sync()
        assert (world.opens(item), world.opens(DEAL)) == (set(), EVERYBODY)

        world.leaves()
        await world.sync()
        await world.sync()
        assert (world.opens(item), world.opens(DEAL)) == (STAFF, STAFF)

    async def test_and_comes_back_while_a_sync_runs(self, world: _World) -> None:
        """It has found no external user, so this one gets nothing from it."""
        item = await self.staged(world)
        world.leaves()
        world.org.meanwhile = [(WHO_IS_EXTERNAL, world.joins)]

        await world.sync()
        assert world.org.meanwhile == []
        assert (world.opens(item), world.opens(DEAL)) == (set(), STAFF)

        await world.sync()
        assert (world.opens(item), world.opens(DEAL)) == (set(), EVERYBODY)

    async def test_an_employee_who_is_only_a_partner_from_then_on(self, world: _World) -> None:
        """What they held as an employee goes too: that sync has left the files open."""
        item = TestOneAddressOfTwoUsers.staged(world)
        await world.sync()
        world.org.meanwhile = [(WHO_IS_EXTERNAL, lambda: world.cannot_sign_in(EVE))]

        await world.sync()
        assert world.org.meanwhile == []
        assert (world.opens(item), world.opens(DEAL)) == (STAFF, STAFF)

        await world.sync()
        assert (world.opens(item), world.opens(DEAL)) == (set(), {*STAFF, BOTH})

    @pytest.mark.parametrize("before", ["switched off", "frozen", "not hired yet"])
    async def test_a_partner_who_is_an_employee_from_then_on(self, world: _World, before: str) -> None:
        """While Salesforce does not say what the employee's user may open, they keep what they hold as a partner. So the files
        stay closed until it has said it."""
        item = TestOneAddressOfTwoUsers.staged(world)
        world.org.shut = {(EVE, DEAL)}
        if before == "not hired yet":
            del world.org.rows["User"][EVE]
        else:
            world.cannot_sign_in(EVE, before)
        world.link(PARTNER, BOTH)
        await world.sync()
        assert (world.opens(item), world.opens(DEAL)) == (set(), {*STAFF, BOTH})

        world.org.rows.get("UserLogin", {}).clear()
        world.user(EVE, "Standard", BOTH)
        world.org.unsaid = {EVE}
        for sync in (world.sync, world.sync, world.full_sync, world.sync):
            await sync()
            assert (world.opens(item), world.opens(DEAL)) == (set(), {*STAFF, BOTH})

        world.org.unsaid = set()
        await world.sync()
        assert (world.opens(item), world.opens(DEAL)) == (set(), STAFF)
        await world.sync()
        assert (world.opens(item), world.opens(DEAL)) == (STAFF, STAFF)


@pytest.mark.parametrize("answer", ["refused for good", "half of it"])
async def test_nobody_can_say_who_is_external(world: _World, answer: str) -> None:
    """Then everybody may be. Half an answer can lack the one who is."""
    item = world.somebody_adds(REPORT, "Opportunity", DEAL)
    await world.sync()
    assert world.opens(item) == STAFF

    if answer == "half of it":
        world.org.cut = ("User", "Id")
    else:
        world.org.denied = {WHO_IS_EXTERNAL}
    await world.sync()
    assert (world.opens(item), world.opens(world.item)) == (set(), STAFF)

    world.org.denied, world.org.cut = set(), None
    for _ in range(2):
        await world.sync()
    assert world.opens(item) == STAFF


async def test_a_sync_that_fails_opens_no_new_one(world: _World) -> None:
    world.partner()
    await world.sync()
    item, for_all = await _by_its_date(world)

    world.org.refused = {WHO_IS_EXTERNAL}
    with pytest.raises(IncompleteSyncError):
        await world.connector.run_sync()

    assert (world.opens(item), world.opens(for_all)) == (set(), EVERYBODY)
