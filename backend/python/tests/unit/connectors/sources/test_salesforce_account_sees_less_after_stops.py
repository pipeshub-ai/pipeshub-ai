"""An account that sees less of Salesforce than before takes nothing away from people either where the sync stops and its
access step runs all the same, where products are read person by person, where a rule hides tasks, and where a file is
private or for internal users only."""

from __future__ import annotations

import contextlib
import itertools
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from fastapi import HTTPException

from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from tests.support.trash_store import LIVE, TRASH
from tests.unit.connectors.sources.salesforce_http_world import (
    ADMIN,
    ANOTHER_REP,
    CASE,
    CASE_FILE,
    DEAL,
    DEAL_FILE,
    PEOPLE,
    PLAN,
    PRODUCT,
    PRODUCTS,
    REP,
    TASK,
    HttpWorld,
    refused,
)
from tests.unit.connectors.sources.test_salesforce_account_sees_less import (
    EVERY_THIRD,
    LESS,
    TAKEN,
    _sees_all_again,
    _sees_by_shares,
    _small_account,
    _sync_until_the_allowance_ends,
    _told_little,
    _with_a_change_on_the_way,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.unit.connectors.sources.salesforce_http_world import Asked

STOPPED = (HTTPException, IncompleteSyncError, RuntimeError)
TRIES = 6  # of one request without an answer
WEST = "00E000000000077EAA"
OWN_TASKS_ONLY = {
    "Id": "0wZ000000000001AAA", "DeveloperName": "Own_tasks", "IsActive": True, "TargetEntity": "Task",
    "EnforcementType": "Restrict", "UserCriteria": f"$User.UserRoleId = '{WEST}'", "RecordFilter": "OwnerId = $User.Id",
}
COMPARED = {"User": {"Id": "id", "UserRoleId": "reference"}, "Task": {"Id": "id", "OwnerId": "reference"}}


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> HttpWorld:
    world = await HttpWorld(monkeypatch).start()
    await world.sync()
    return world


def _lost(before: dict[str, tuple[Any, ...]], world: HttpWorld) -> dict[str, tuple[Any, Any]]:
    now = world.state()
    return {item: (kept, now.get(item)) for item, kept in before.items() if now.get(item) != kept}


@pytest.mark.parametrize("less", ["View All Data", "View All Users", "Read on Case", "a small account"])
async def test_at_whatever_request_the_line_is_cut_nothing_is_taken_away(world: HttpWorld, less: str) -> None:
    """No try of one request gets an answer, which ends the sync. The access step after it gets its answers."""
    before, wrong, stopped = world.state(), {}, 0
    for n in itertools.count(1):
        _sees_all_again(world)
        await world.sync()
        assert world.state() == before
        LESS[less][0](world)
        cut: list[tuple[str, str]] = []

        def trouble(at: int, asked: Asked, cut: list = cut, n: int = n) -> httpx.ConnectError | None:
            request = (asked.path, asked.soql)
            if at == n or (cut and request == cut[0] and len(cut) < TRIES):
                cut.append(request)
                return httpx.ConnectError("cut")
            return None

        world.org.trouble = trouble
        try:
            await world.sync()
        except STOPPED:
            stopped += 1
        world.org.trouble = lambda _n, _asked: None
        if not cut:
            break  # there was no such request
        if lost := _lost(before, world):
            wrong[n, *cut[0]] = sorted(lost)[:3]
    assert stopped > 20
    assert not wrong


@pytest.mark.parametrize("fails_at", ["FROM User ", "FROM Opportunity", "FROM ContentVersion"])
@pytest.mark.parametrize("less", LESS)
async def test_while_a_step_gets_errors_nothing_is_taken_away(world: HttpWorld, less: str, fails_at: str) -> None:
    before, failed = world.state(), []
    LESS[less][0](world)

    def trouble(_n: int, asked: Asked) -> httpx.Response | None:
        if fails_at in asked.soql and " WHERE Id IN" not in asked.soql and len(failed) <= TRIES:
            failed.append(asked.soql)
            return refused(503, "SERVER_UNAVAILABLE")
        return None

    world.org.trouble = trouble
    with contextlib.suppress(*STOPPED):
        await world.sync()
    assert failed
    assert not _lost(before, world)


@pytest.mark.parametrize("busy", [False, True], ids=["the line is cut", "too many long requests"])
@pytest.mark.parametrize("cut_at", ["FROM Product2", "FROM UserRole", "FROM Lead", "FROM ContentVersion"])
async def test_what_salesforce_took_goes_also_with_a_sync_that_stops(world: HttpWorld, cut_at: str, busy: bool) -> None:
    """Salesforce tells "too many at once" by the code of the day's limit, after which nothing would be asked."""
    before, cut = world.state(), []
    world.org.share(DEAL, REP, None)

    def trouble(_n: int, asked: Asked) -> httpx.ConnectError | httpx.Response | None:
        if cut_at in asked.soql and len(cut) < TRIES:
            cut.append(asked.soql)
            too_many = refused(403, "REQUEST_LIMIT_EXCEEDED", "ConcurrentPerOrgLongTxn Limit exceeded.")
            return too_many if busy else httpx.ConnectError("cut")
        return None

    world.org.trouble = trouble
    with pytest.raises(STOPPED):
        await world.sync()
    assert cut
    assert _lost(before, world).keys() == {DEAL}
    assert world.trash.readers(DEAL) == set(PEOPLE.values()) - {PEOPLE[REP]}


@pytest.mark.parametrize("sync", ["sync", "full_sync"])
@pytest.mark.parametrize("change", [
    *(pytest.param(LESS[less][0], id=less) for less in ("Read on Product2", "View Setup", "View All Users", "a small account")),
    pytest.param(_told_little, id="View Setup, and it sees them all"),
])
async def test_products_read_person_by_person_are_kept_as_long(
    world: HttpWorld, change: Callable[[HttpWorld], None], sync: str,
) -> None:
    world.org.products_open = False
    for person in PEOPLE:
        world.org.share(PRODUCT, person, "Read")
    await world.sync()
    before = world.state()
    assert world.trash.readers(PRODUCT) >= set(PEOPLE.values())
    change(world)

    for day in (0, 13):
        world.org.days = day
        await getattr(world, sync)()
        assert not _lost(before, world), day
    world.org.days = 14
    await getattr(world, sync)()
    assert world.trash.readers(PRODUCT) <= {"admin@example.com", PEOPLE[REP]}

    _sees_all_again(world)
    await getattr(world, sync)()
    assert world.state() == before


MORE_PRODUCTS = [f"01t00000000{n:04}AAA" for n in range(2, 13)]
VIEW_ALL_DATA = "View All Data for Product2"


async def _products_shared_one_by_one(world: HttpWorld) -> dict[str, tuple[Any, ...]]:
    """Twelve of them, each of which everybody may read. What is stored after a sync that saw them all."""
    world.org.products_open = False
    for product in MORE_PRODUCTS:
        world.org.add("Product2", product, Name=f"Part {product[11:15]}", ProductCode=product[11:15], IsActive=True,
                      LastModifiedDate=world.org.now(), SystemModstamp=world.org.now())
    for person, product in itertools.product(PEOPLE, (PRODUCT, *MORE_PRODUCTS)):
        world.org.share(product, person, "Read")
    await world.sync()
    before = world.state()
    assert all(world.trash.readers(product) >= set(PEOPLE.values()) for product in (PRODUCT, *MORE_PRODUCTS))
    return before


def _sees_only_some_products(world: HttpWorld, unseen: list[str]) -> None:
    """All the rest is shared with the account."""
    _sees_by_shares(world)
    world.org.rights[ADMIN] |= {"ViewAllUsers"}
    world.org.sees[ADMIN] -= {*unseen}


@pytest.mark.parametrize("sync", ["sync", "full_sync"])
class TestProductsSharedOneByOne:
    @pytest.mark.parametrize("unseen", [1, 6, 9])
    async def test_those_out_of_sight_are_kept_and_the_right_is_named(
        self, world: HttpWorld, unseen: int, sync: str,
    ) -> None:
        before, out = await _products_shared_one_by_one(world), MORE_PRODUCTS[:unseen]
        _sees_only_some_products(world, out)
        for day in (0, 13):
            world.org.days = day
            await getattr(world, sync)()
            assert not _lost(before, world), day
            assert VIEW_ALL_DATA in world.notices()

        world.org.days = 14
        await getattr(world, sync)()
        assert _lost(before, world).keys() == {*out}, "the others stay open"
        assert not set().union(*map(world.trash.readers, out))
        assert {world.trash.where(product) for product in out} == {LIVE}

        _sees_all_again(world)
        await getattr(world, sync)()
        assert world.state() == before

    async def test_those_somebody_closed_to_the_account_close_at_once(self, world: HttpWorld, sync: str) -> None:
        await _products_shared_one_by_one(world)
        _sees_only_some_products(world, [])
        await world.sync()
        before = world.state()
        world.org.sees[ADMIN] -= {MORE_PRODUCTS[0]}

        await getattr(world, sync)()

        assert _lost(before, world).keys() == {MORE_PRODUCTS[0]}
        assert not world.trash.readers(MORE_PRODUCTS[0])
        assert world.trash.where(MORE_PRODUCTS[0]) == LIVE

    async def test_then_a_lost_right_closes_no_others_once_all_are_open_again(self, world: HttpWorld, sync: str) -> None:
        await _products_shared_one_by_one(world)
        _sees_only_some_products(world, [])
        await world.sync()
        world.org.sees[ADMIN] -= {MORE_PRODUCTS[0]}
        await world.sync()
        world.org.products_open = True
        world.org.may_not_read[ADMIN] = {"Product2"}

        await getattr(world, sync)()

        assert world.trash.group_readers(PRODUCTS) >= {*PEOPLE.values()}

    async def test_a_deleted_one_goes(self, world: HttpWorld, sync: str) -> None:
        before = await _products_shared_one_by_one(world)
        _sees_only_some_products(world, MORE_PRODUCTS[:2])
        world.org.days = 1
        world.org.set_deleted(MORE_PRODUCTS[5], deleted=True)

        await getattr(world, sync)()

        assert _lost(before, world).keys() == {MORE_PRODUCTS[5]}
        assert world.trash.where(MORE_PRODUCTS[5]) == TRASH

    async def test_who_is_out_of_sight_keeps_products_that_are_closed_meanwhile(self, world: HttpWorld, sync: str) -> None:
        """They read them through the group of all products so far, and Salesforce does not say which of them are theirs."""
        everybody = {*PEOPLE.values()}
        assert world.trash.group_readers(PRODUCTS) >= everybody
        world.org.products_open = False
        for person in PEOPLE:
            world.org.share(PRODUCT, person, "Read")
        LESS["View All Users"][0](world)

        for day in (0, 13):
            world.org.days = day
            await getattr(world, sync)()
            assert world.trash.group_readers(PRODUCTS) | world.trash.readers(PRODUCT) >= everybody, day
        world.org.days = 14
        await getattr(world, sync)()
        assert not (world.trash.group_readers(PRODUCTS) | world.trash.readers(PRODUCT)) & everybody

        _sees_all_again(world)
        await getattr(world, sync)()
        assert world.trash.readers(PRODUCT) >= everybody
        assert not world.trash.group_readers(PRODUCTS)


@pytest.mark.parametrize("change", [
    pytest.param(LESS["View Setup"][0], id="View Setup"), pytest.param(LESS["View All Data"][0], id="View All Data"),
    pytest.param(_told_little, id="View Setup, and it sees them all"),
])
async def test_products_shared_one_by_one_close_also_where_no_sync_comes_to_its_end(
    world: HttpWorld, change: Callable[[HttpWorld], None],
) -> None:
    """Who may read products at all is told with View Setup only."""
    before = await _products_shared_one_by_one(world)
    change(world)
    await world.sync()
    for day in (13, 14):
        world.org.days = day
        await _sync_until_the_allowance_ends(world, early=True)
        assert _lost(before, world).keys() >= {PRODUCT, *MORE_PRODUCTS} if day == 14 else not _lost(before, world)
    assert not set().union(*map(world.trash.readers, (PRODUCT, *MORE_PRODUCTS)))


@pytest.mark.parametrize("sync", ["sync", "full_sync"])
async def test_a_rule_on_tasks_takes_nothing_from_people_the_account_does_not_see(world: HttpWorld, sync: str) -> None:
    """Nobody could say what the rule leaves them, so they keep what they had."""
    for person in PEOPLE:
        world.org.rows["User"][person]["UserRoleId"] = WEST if person == REP else None
    roles = world.org.rows["UserRole"]
    roles[WEST] = {**next(iter(roles.values())), "Id": WEST, "Name": "West", "ParentRoleId": None}

    def with_the_rule(_n: int, asked: Asked) -> httpx.Response | None:
        *_, sobject, what = asked.path.split("/")
        if (sobject, what) == ("tooling", "query"):
            return httpx.Response(200, json={"records": [OWN_TASKS_ONLY], "done": True, "size": 1})
        if what != "describe" or sobject not in COMPARED:
            return None
        listed = {field["name"]: field for field in world.org._described(sobject).json()["fields"]}
        return httpx.Response(200, json={"label": sobject, "fields": [
            {"name": name, "label": name, "relationshipName": None, "custom": False, **listed.get(name, {}),
             "type": COMPARED[sobject].get(name, "string")}
            for name in sorted(listed.keys() | COMPARED[sobject])
        ]})

    world.org.trouble = with_the_rule
    await world.sync()
    before = world.state()
    assert PEOPLE[REP] not in world.trash.readers(TASK), "the rule holds"
    assert PEOPLE[ANOTHER_REP] in world.trash.readers(TASK)

    LESS["View All Users"][0](world)
    await getattr(world, sync)()
    assert not _lost(before, world), world.notices()


def _make_private(world: HttpWorld, owner: str) -> None:
    now = world.org.now()
    del world.org.rows["ContentDocumentLink"][f"{PLAN}-{ADMIN}"]
    world.org.share_file(PLAN, owner)
    world.org.rows["ContentDocument"][PLAN].update(
        OwnerId=owner, SharingPrivacy="P", LastModifiedDate=now, SystemModstamp=now)


@pytest.mark.parametrize("sync", ["sync", "full_sync"])
async def test_a_private_file_of_somebody_else_stays_on_a_record_the_account_sees(world: HttpWorld, sync: str) -> None:
    """Asked by the file, Salesforce does not name its records to a small account; asked by the record it names the file."""
    _make_private(world, ANOTHER_REP)
    for n in range(5, 9):  # so that it is one of several
        world.org.add_file(f"06900000000000{n}AAA", f"open{n}.pdf", DEAL, "Opportunity")
    await world.sync()
    before = world.state()
    assert world.trash.readers(DEAL_FILE) == {PEOPLE[ANOTHER_REP]}
    _small_account(world)
    world.org.sees[REP] |= {CASE}
    asked_by_file = []

    def without_the_private_one(_n: int, asked: Asked) -> httpx.Response | None:
        by_file = PLAN[:15] in asked.soql and "ContentDocumentId IN" in asked.soql
        if not by_file and not asked.soql.startswith("SELECT Id FROM ContentDocument"):
            return None
        asked_by_file.append(asked.soql)
        rows = world.org._query(asked.soql, deleted=False).data["records"]
        rows = [row for row in rows if (row.get("ContentDocumentId") or row["Id"]) != PLAN]
        return httpx.Response(200, json={"records": rows, "done": True, "totalSize": len(rows)})

    world.org.trouble = without_the_private_one
    for day in (0, 1):
        world.org.days = day
        await getattr(world, sync)()
        assert asked_by_file
        assert not _lost(before, world), (day, world.notices())


async def test_who_loses_a_private_file_loses_it_also_with_a_sync_that_stops(world: HttpWorld) -> None:
    _make_private(world, ANOTHER_REP)
    world.org.share_file(PLAN, REP)
    await world.sync()
    assert world.trash.readers(DEAL_FILE) == {PEOPLE[ANOTHER_REP], PEOPLE[REP]}
    del world.org.rows["ContentDocumentLink"][f"{PLAN}-{REP}"]
    world.org.trouble = lambda _n, asked: httpx.ConnectError("cut") if "FROM Product2" in asked.soql else None

    with pytest.raises(STOPPED):
        await world.sync()

    assert world.trash.readers(DEAL_FILE) == {PEOPLE[ANOTHER_REP]}


def _open_to(world: HttpWorld, **who: str) -> None:
    """Who finds each file through its record: "AllUsers", or only "InternalUsers"."""
    for link, visibility in {DEAL_FILE: who["deal_file"], CASE_FILE: who["case_file"]}.items():
        world.org.rows["ContentDocumentLink"][link]["Visibility"] = visibility


def _takes_access_from_its_record(world: HttpWorld, file: str) -> bool:
    return bool(world.trash.inherits_from(file))


@pytest.mark.parametrize("sync", ["sync", "full_sync"])
class TestFilesForInternalUsersOnly:
    """Nobody reads them here while an external user has an account."""

    async def test_an_external_user_the_account_does_not_see_any_more_still_closes_them(
        self, world: HttpWorld, sync: str,
    ) -> None:
        _open_to(world, deal_file="InternalUsers", case_file="AllUsers")
        world.org.rows["User"][ANOTHER_REP]["UserType"] = "PowerPartner"
        await world.sync()
        assert not _takes_access_from_its_record(world, DEAL_FILE)
        assert _takes_access_from_its_record(world, CASE_FILE)
        before = world.state()

        LESS["View All Users"][0](world)
        for day in (0, 13):
            world.org.days = day
            await getattr(world, sync)()
            assert not _lost(before, world), day

    async def test_a_file_out_of_sight_was_open_to_the_external_user_too(self, world: HttpWorld, sync: str) -> None:
        """It would have been closed before if it had not been for all users."""
        _open_to(world, deal_file="AllUsers", case_file="AllUsers")
        world.org.rows["User"][ANOTHER_REP]["UserType"] = "PowerPartner"
        await world.sync()
        before = world.state()
        assert _takes_access_from_its_record(world, CASE_FILE)

        LESS["View All on cases"][0](world)
        for day in (0, 13):
            world.org.days = day
            await getattr(world, sync)()
            assert not _lost(before, world), day
        world.org.days = 14
        await getattr(world, sync)()
        assert not _takes_access_from_its_record(world, CASE_FILE)

    async def test_people_the_account_does_not_see_any_more_are_not_taken_for_external_ones(
        self, world: HttpWorld, sync: str,
    ) -> None:
        _open_to(world, deal_file="InternalUsers", case_file="AllUsers")
        await world.sync()
        before = world.state()
        assert _takes_access_from_its_record(world, DEAL_FILE)

        LESS["View All Users"][0](world)
        await getattr(world, sync)()

        assert not _lost(before, world)


@EVERY_THIRD
@pytest.mark.parametrize("taken", ["View All Data", "its group"])
async def test_a_file_that_goes_out_of_sight_while_a_sync_runs_was_open_to_the_external_user_too(
    world: HttpWorld, taken: str, start: int,
) -> None:
    """The sync looked before that. It closes no file as one for internal users only before it has looked again."""
    has, left = TAKEN[taken]
    _open_to(world, deal_file="AllUsers", case_file="AllUsers")
    world.org.rows["User"][ANOTHER_REP]["UserType"] = "PowerPartner"
    has(world)
    await world.sync()
    before, wrong, noticed = world.state(), {}, 0
    async for at in _with_a_change_on_the_way(world, "sync", has, left, start=start):
        noticed += any(words in world.notices() for words in ("the account lost a right", "does not see all"))
        if lost := _lost(before, world):
            wrong[at.path, at.soql[:80]] = lost
    assert not wrong
    assert noticed, "in the same sync"


@pytest.mark.parametrize("day", [0, 14], ids=["", "on the day that files on cases close"])
async def test_no_external_user_is_let_in_while_files_cannot_be_closed(world: HttpWorld, day: int) -> None:
    _open_to(world, deal_file="InternalUsers", case_file="InternalUsers")
    await world.sync()
    assert _takes_access_from_its_record(world, DEAL_FILE)
    lost = {"ContentDocumentLink", "ContentVersion", "ContentDocument"}
    if day:
        world.org.may_not_read[ADMIN] = {"Case"}
        await world.sync()
        lost |= {"Case"}
        world.org.days = day - 1
        world.org.may_not_read[ADMIN] = lost
        await world.sync()
        world.org.days = day
    partner = "005000000000009AAA"
    world.org.add("User", partner, Email="pat@partner.example", FirstName="Pat", LastName="Ng", IsActive=True,
                  UserType="PowerPartner", ProfileId="00e000000000001AAA")
    world.org.share(DEAL, partner, "Read")
    world.trash.add_user("pat@partner.example")
    world.org.may_not_read[ADMIN] = lost

    await world.sync()

    assert _takes_access_from_its_record(world, CASE_FILE) == (not day)
    assert _takes_access_from_its_record(world, DEAL_FILE)
    assert "pat@partner.example" not in world.trash.readers(DEAL)

    world.org.days = day + 14  # the files are closed to everybody now
    await world.sync()
    await world.sync()

    assert not _takes_access_from_its_record(world, DEAL_FILE)
    assert "pat@partner.example" in world.trash.readers(DEAL)


async def test_a_private_file_closes_with_its_record_after_two_weeks(world: HttpWorld) -> None:
    """Its owner reads it on the deal, where Salesforce still shows it."""
    on_case = f"{PLAN}-{CASE}"
    world.org.add("ContentDocumentLink", on_case, ContentDocumentId=PLAN, LinkedEntityId=CASE, LinkedEntity={"Type": "Case"})
    _make_private(world, ANOTHER_REP)
    await world.sync()
    assert world.trash.readers(on_case) == {PEOPLE[ANOTHER_REP]}

    LESS["View All on cases"][0](world)
    for day, readers in ((0, {PEOPLE[ANOTHER_REP]}), (13, {PEOPLE[ANOTHER_REP]}), (14, set())):
        world.org.days = day
        await world.sync()
        assert world.trash.readers(on_case) == readers, day
        assert world.trash.readers(DEAL_FILE) == {PEOPLE[ANOTHER_REP]}, day
