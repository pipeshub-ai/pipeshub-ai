"""An account that sees less of Salesforce than before takes nothing away from people, and what is really gone still goes.

Salesforce says neither "you may not see this record" nor whose access it cannot tell: both are just missing from its
answers. The whole connector runs over a Salesforce behind HTTP (``salesforce_http_world.py``), whose accounts hold rights.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import re
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.sources.salesforce.steps import OPPORTUNITY_SOQL
from app.connectors.sources.salesforce.sync_notices import (
    CHATTER_NEEDS_VIEW_ALL,
    RIGHTS_CHANGED,
    sees_less,
)
from tests.support.trash_store import LIVE, TRASH, TrashStore
from tests.unit.connectors.sources.salesforce_http_world import (
    ACME,
    ADMIN,
    ANOTHER_REP,
    CASE,
    CASE_FILE,
    CONFIG,
    CONNECTOR_ID,
    DAY_MS,
    DEAL,
    DEAL_FILE,
    DEALS,
    HEAD,
    PEOPLE,
    PLAN,
    PRODUCT,
    PRODUCTS,
    REP,
    SALES,
    SCAN,
    SEES_ALL,
    SHARED,
    TASK,
    TEAM,
    VIEW_ALL_ON_EACH,
    HttpWorld,
    Salesforce,
    _Store,
    day_spent,
    refused,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from typing import Any

    from tests.unit.connectors.sources.salesforce_http_world import Asked

NEW_CASE, NEW_TASK, NEW_PLAN = "500000000000002AAA", "00T000000000002AAA", "069000000000003AAA"
# An account with these is told all about itself, and sees no record by them.
TOLD_ALL = frozenset({"ViewSetup", "ViewRoles"})
# A change at each request of a sync takes three syncs each time: here at every third, at the others in the nightly run.
EVERY_THIRD = pytest.mark.parametrize("start", [1, *(pytest.param(n, marks=pytest.mark.stress) for n in (2, 3))])


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> HttpWorld:
    """Everything is stored, read by an admin."""
    world = await HttpWorld(monkeypatch).start()
    await world.sync()
    assert not world.notices()
    return world


def _rights(*without: str, no: str | None = None) -> Callable[[HttpWorld], None]:
    """The admin keeps its account and holds "View All" on each object, but for some; it may not read ``no`` at all."""
    def change(world: HttpWorld) -> None:
        world.org.rights[ADMIN] = VIEW_ALL_ON_EACH - {*without, no}
        world.org.may_not_read[ADMIN] = {no} if no else set()
    return change


def _sees_by_shares(world: HttpWorld) -> None:
    """No right to see everything, but every record and person is shared with the account."""
    world.org.rights[ADMIN] = TOLD_ALL
    world.org.sees[ADMIN] = {row_id for rows in world.org.rows.values() for row_id in rows}


def _told_little(world: HttpWorld) -> None:
    """The same for one without View Setup. Of what decides what it sees Salesforce tells it its groups, and not its role or
    its "View All" on cases."""
    _sees_by_shares(world)
    world.org.rights[ADMIN] = frozenset({"ViewAllUsers", "Case"})


_memberships = itertools.count(1)


def _in_its_group(world: HttpWorld) -> None:
    _sees_by_shares(world)
    group = world.org.rows["Group"][TEAM]["GroupMembers"]
    group["records"] = [{
        "Id": f"011{next(_memberships):012}AAA", "UserOrGroupId": ADMIN, "UserOrGroup": {"Email": "admin@example.com"},
    }]


def _out_of_its_group(world: HttpWorld) -> None:
    world.org.rows["Group"][TEAM]["GroupMembers"]["records"] = []
    world.org.sees[ADMIN].difference_update({REP, ACME, DEAL, CASE, TASK, PLAN, SCAN})


def _small_account(world: HttpWorld) -> None:
    """Somebody signed in with an account that sees what a seller sees."""
    world.org.rights[REP] = frozenset()
    world.org.may_not_read[REP] = {"Product2", "Lead"}
    world.org.sees[REP] = {ACME, DEAL}
    world.sign_in(REP)


def _licence_without_cases(world: HttpWorld) -> None:
    """Such an account can hold View All Data, which goes with Read on every object its licence has."""
    world.org.may_not_read[ADMIN] = {"Case"}


WHICH_ARE_SHOWN, WHAT_IT_MAY = "SELECT Id FROM ", "SELECT PermissionsViewAllData, "
WHICH_PROFILE, WHICH_ROLE, IN_WHICH_GROUPS = "SELECT ProfileId FROM ", "SELECT UserRoleId, ", "SELECT GroupId FROM "
WHICH_SETS, VIEW_ALL_IN_THEM = "SELECT PermissionSetId FROM ", "SELECT SobjectType FROM "
WHAT_IT_WAS_GIVEN, WHO_READS_PRODUCTS = "SELECT Id, PermissionSetId, ", "SELECT AssigneeId FROM "
WHO_HAS_WHICH_ROLE = "SELECT Id, Email, UserRoleId "  # the first question after it looked
# Where the questions about the other records go, many at once.
WHO_READS_WHAT = "/composite"


async def _sync_without_an_answer_to(world: HttpWorld, question: str, status: int = 503, code: str = "SERVER_UNAVAILABLE") -> None:
    world.org.trouble = lambda _n, asked: refused(status, code) if asked.soql.startswith(question) else None
    await world.sync()
    assert [asked for asked in world.org.asked if asked.status == status and asked.soql.startswith(question)]
    world.org.trouble = lambda _n, _asked: None


async def _sync_until_the_allowance_ends(world: HttpWorld, *, early: bool = False) -> None:
    """The org has used up its requests of the day when PipesHub comes to ask who reads what. ``early``: once it has looked."""
    world.org.trouble = lambda _n, asked: day_spent() if (
        asked.soql.startswith(WHO_HAS_WHICH_ROLE) if early
        else asked.path.endswith(WHO_READS_WHAT) or asked.soql.startswith(WHO_READS_PRODUCTS)
    ) else None
    with pytest.raises(HTTPException):
        await world.sync()
    world.org.trouble = lambda _n, _asked: None
    assert "API limit reached" in world.notices()


def _the_store_does_not_list_what_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    listed = TrashStore.get_nodes_by_filters

    async def unreadable(store: TrashStore, collection: str, filters: dict[str, Any], **options: object) -> list[dict[str, Any]]:
        if "indexingStatus" in filters:
            raise ConnectionError("the store is down")
        return await listed(store, collection, filters, **options)
    monkeypatch.setattr(TrashStore, "get_nodes_by_filters", unreadable)


def _get_no_answer(_world: HttpWorld, asked: Asked) -> httpx.Response | None:
    return refused(503, "SERVER_UNAVAILABLE") if re.search(r" FROM Opportunity\b", asked.soql) else None


def _are_refused(world: HttpWorld, _asked: Asked) -> None:
    world.org.may_not_read[ADMIN] = {"Opportunity"}


def _sees_all_again(world: HttpWorld) -> None:
    world.org.may_not_read.clear()
    world.org.rights[ADMIN] = SEES_ALL
    world.sign_in(ADMIN)


def _read(sobject: str) -> str:
    """The right without which Salesforce has no such object for an account."""
    return "Access Activities" if sobject == "Task" else f"Read on {sobject}"


# What the account lost, the rights the admins are told of, and what closes if nobody gives them within two weeks.
LESS: dict[str, tuple[Callable[[HttpWorld], None], list[str], set[str]]] = {
    "View All Data": (
        _rights(*SHARED), ["View All on Account, Case, Opportunity or View All Data", "View All Data for Task"],
        {ACME, CASE, CASE_FILE, TASK, *DEALS, DEAL_FILE},
    ),
    "View All on deals": (_rights("Opportunity"), ["View All on Opportunity or View All Data"], {*DEALS, DEAL_FILE}),
    "View All on cases": (_rights("Case"), ["View All on Case or View All Data"], {CASE, CASE_FILE}),
    "View All Users": (_rights("ViewAllUsers"), ["View All Users"], {ACME, CASE, TASK, *DEALS, PRODUCTS}),
    "View Setup": (_rights("ViewSetup"), ["View Setup and Configuration"], {PRODUCTS}),
    "View Roles": (_rights("ViewRoles"), ["View Roles and Role Hierarchy"], set()),
    **{_read(sobject): (_rights(no=sobject), [_read(sobject)], closes) for sobject, closes in {
        "Account": {ACME}, "Contact": set(), "Lead": set(), "Opportunity": {*DEALS, DEAL_FILE}, "Case": {CASE, CASE_FILE},
        "Task": {TASK}, "Product2": {PRODUCTS},
    }.items()},
    "a licence without cases": (_licence_without_cases, ["Read on Case"], {CASE, CASE_FILE}),
    "a small account": (
        _small_account, ["Read on Lead;", "Read on Product2", "View All on", "View All Users", "View Setup"],
        {ACME, CASE, CASE_FILE, TASK, *DEALS, PRODUCTS},
    ),
}


@pytest.mark.parametrize("sync", ["sync", "full_sync"])
@pytest.mark.parametrize("less", LESS)
async def test_nothing_is_taken_away_and_the_notice_names_the_right(world: HttpWorld, less: str, sync: str) -> None:
    before = world.state()
    assert before[DEAL][3] == frozenset(PEOPLE.values()), "there is access to lose"
    assert before[PRODUCTS][0] > frozenset(PEOPLE.values())
    change, told, _ = LESS[less]

    for changed in (True, False):  # the sync that finds out, and the one after it
        change(world)
        await getattr(world, sync)()

        now = world.state()
        assert {item: (before[item], now.get(item)) for item in before if now.get(item) != before[item]} == {}
        assert now.keys() == before.keys()
        assert not [right for right in told if right not in world.notices()], world.notices()
        assert ("another account" in world.notices()) == (changed and less == "a small account")
        if sync == "full_sync":  # the clean-up after it runs all the same, and it is shown as one that read only a part
            # The others are no records, and nobody has access to them.
            whole = less in ("View Setup", "View Roles", "Read on Contact", "Read on Lead")
            coverage = world.connector.full_sync_coverage()
            assert (coverage.complete, coverage.read_failed) == (True, not whole)


class TestAnAccountThatSeesMostOfAKind:
    """Each record and person it does not see counts."""

    @pytest.mark.parametrize("sync", ["sync", "full_sync"])
    @pytest.mark.parametrize("account", [ADMIN, REP], ids=["View All Data taken away", "another account"])
    async def test_the_rest_is_kept_as_well(self, world: HttpWorld, account: str, sync: str) -> None:
        before, unseen = world.state(), {*DEALS[3:6]}
        world.org.rights[account] = VIEW_ALL_ON_EACH - {"Opportunity"}
        world.org.sees[account] = {*DEALS} - unseen
        world.sign_in(account)
        world.org.share(DEALS[7], ANOTHER_REP, None)

        for day, closed in ((0, set()), (13, set()), (14, unseen)):
            world.org.days = day
            await getattr(world, sync)()
            now = world.state()
            assert now.keys() == before.keys()
            assert {item for item in before if now[item] != before[item]} == {DEALS[7], *closed}, day
            assert "View All on Opportunity or View All Data (" in world.notices()
        assert {world.trash.where(deal) for deal in DEALS} == {LIVE}
        assert set().union(*(world.trash.readers(deal) for deal in unseen)) == set()

        _sees_all_again(world)
        await getattr(world, sync)()

        assert {item for item, now in world.state().items() if now != before[item]} == {DEALS[7]}
        assert "does not see all" not in world.notices()

    async def test_a_question_that_fails_in_between_changes_nothing(self, world: HttpWorld) -> None:
        before = world.state()
        world.org.rights[ADMIN] = VIEW_ALL_ON_EACH - {"Opportunity"}
        world.org.sees[ADMIN] = {*DEALS[1:]}
        await world.sync()
        await _sync_without_an_answer_to(world, WHICH_ARE_SHOWN + "Opportunity")

        await world.sync()

        assert world.state() == before
        assert "View All on Opportunity" in world.notices()

    async def test_it_reads_no_more_with_every_sync(self, world: HttpWorld) -> None:
        """Each sync goes on where the last one stopped, and asks for the older tasks and files of a new record once."""
        org, came = world.org, []
        org.rights[ADMIN] = TOLD_ALL | {"Account", "ViewAllUsers"}
        for day in (1, 2, 3):
            org.days = day
            deal = f"00600000000002{day}AAA"
            org.add("Opportunity", deal, Name=f"Day {day}", StageName="Open", OwnerId=ADMIN, AccountId=ACME,
                    Account={"Name": "Acme"}, LastModifiedDate=org.now(), SystemModstamp=org.now())
            org.sees[ADMIN].add(deal)

            await world.sync()

            assert world.trash.where(deal) == LIVE
            assert "View All on Case, Opportunity or View All Data" in world.notices()
            asked = [request.soql for request in org.asked]
            since = {
                datetime.strptime(at, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
                for soql in asked for at in re.findall(r">=? (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", soql)
                if "ExpirationDate" not in soql  # that of a permission
            }
            assert min(since) > datetime.now(timezone.utc) + timedelta(days=day - 1, hours=-1), "from the last sync on"
            assert not [soql for soql in asked if re.search(r" FROM Account(?! WHERE)", soql)]
            assert [soql for soql in asked if deal[:15] in soql]
            assert not [
                soql for soql in asked for earlier in came
                if earlier[:15] in soql and " FROM ContentDocumentLink " not in soql
            ]
            came.append(deal)


# Out of sight of an account that sees what is shared with it, and what that closes: the file on the case goes with it.
CLOSED, CLOSES = {*DEALS[1:], CASE, TASK, SCAN}, {*DEALS[1:], CASE, TASK, CASE_FILE}


class TestWhatIsClosedToAnAccountThatHoldsAllItDid:
    """Somebody closed it in Salesforce, so the access goes at once. What is stored stays."""

    @pytest.mark.parametrize("sync", ["sync", "full_sync"])
    @pytest.mark.parametrize("account", [_sees_by_shares, _told_little])
    async def test_a_closed_default_closes_at_once_and_an_open_one_opens(
        self, world: HttpWorld, account: Callable[[HttpWorld], None], sync: str,
    ) -> None:
        account(world)
        world.org.rights[ADMIN] -= {"Case"}
        await world.sync()
        before = world.state()
        world.org.sees[ADMIN] -= CLOSED
        world.org.share(DEAL, REP, None)

        for told in (["View All on Opportunity or View All Data (closed, about 10 record(s))"],
                     ["View All on Case, Opportunity or View All Data (closed, about 10 record(s))",
                      "View All Data for Task (closed, 1 record(s))"]):
            await getattr(world, sync)()

            now = world.state()
            assert now.keys() == before.keys()
            assert {item for item in before if now[item] != before[item]} == {DEAL, *CLOSES}
            assert set().union(*(world.trash.readers(item) for item in CLOSES)) == set()
            assert not now[CASE_FILE][2], "nor through the case"
            assert {world.trash.where(item) for item in (*DEALS, CASE, TASK, CASE_FILE)} == {LIVE}
            named = re.findall(r"View All (?!Users)[^;.]*? \(closed[^)]*\(s\)\)", world.notices())
            assert named == told, "a few may just have been deleted, so they are told of with the second sync"

        world.org.sees[ADMIN] |= CLOSED
        await getattr(world, sync)()

        assert {item for item, now in world.state().items() if now != before[item]} == {DEAL}
        assert world.trash.readers(DEAL) == set(PEOPLE.values()) - {PEOPLE[REP]}
        assert "closed" not in world.notices()
        assert ("View Setup" in world.notices()) == ("does not see all" in world.notices()) == (account is _told_little)

    async def test_a_sync_that_stops_before_it_closes_it_does_not_say_closed(self, world: HttpWorld) -> None:
        _sees_by_shares(world)
        await world.sync()
        before = world.state()
        world.org.sees[ADMIN] -= CLOSED

        await _sync_until_the_allowance_ends(world)
        assert {item for item, now in world.state().items() if now != before[item]} <= {CASE_FILE}
        assert "does not see all" not in world.notices()

        await world.sync()
        assert {item for item, now in world.state().items() if now != before[item]} == CLOSES
        assert "(closed" in world.notices()

    @EVERY_THIRD
    @pytest.mark.parametrize("sync", ["sync", "full_sync"])
    @pytest.mark.parametrize("account", [_sees_by_shares, _told_little])
    async def test_while_a_sync_runs_it_closes_with_the_next_one_at_the_latest(
        self, world: HttpWorld, account: Callable[[HttpWorld], None], sync: str, start: int,
    ) -> None:
        account(world)
        world.org.rights[ADMIN] -= {"Case"}
        await world.sync()
        before, wrong, at_once = world.state(), {}, 0

        def closed() -> set[str]:
            now = world.state()
            assert {world.trash.where(item) for item in (*DEALS, CASE, TASK, CASE_FILE)} == {LIVE}
            return {item for item in before if now.get(item) != before[item]}

        def close(world: HttpWorld) -> None:
            world.org.rights[ADMIN] -= {"Case"}
            world.org.sees[ADMIN] -= CLOSED

        async for at in _with_a_change_on_the_way(world, sync, account, close, start=start):
            first = closed()
            at_once += first == CLOSES
            await world.sync()
            if not first <= CLOSES or closed() != CLOSES:
                wrong[at.path, at.soql[:80]] = (first ^ CLOSES, closed() ^ CLOSES)
        assert not wrong
        assert at_once

    @pytest.mark.parametrize("question", [
        WHICH_ARE_SHOWN + "Opportunity", WHAT_IT_MAY, WHICH_PROFILE, WHICH_ROLE, IN_WHICH_GROUPS,
    ], ids=["which are shown", "what it may", "its profile", "its role", "its groups"])
    @pytest.mark.parametrize("account", [_sees_by_shares, _told_little])
    async def test_a_question_that_fails_later_keeps_nothing_open(
        self, world: HttpWorld, account: Callable[[HttpWorld], None], question: str,
    ) -> None:
        """What was closed before stays closed, and the next sync knows again that the account holds all it did."""
        account(world)
        await world.sync()
        world.org.sees[ADMIN].remove(DEALS[3])
        await world.sync()

        world.org.days = 3
        await _sync_without_an_answer_to(world, question)
        assert {deal for deal in DEALS if not world.trash.readers(deal)} == {DEALS[3]}
        world.org.days = 4
        world.org.sees[ADMIN].remove(DEALS[4])
        await world.sync()

        assert {deal for deal in DEALS if not world.trash.readers(deal)} == {*DEALS[3:5]}

    @pytest.mark.parametrize("question", [WHICH_SETS, VIEW_ALL_IN_THEM], ids=["its permission sets", "View All in them"])
    async def test_nor_does_one_about_view_all_on_single_objects(self, world: HttpWorld, question: str) -> None:
        """No answer is no loss: the account still sees all accounts and cases by right, and the deals shared with it."""
        _sees_by_shares(world)
        world.org.rights[ADMIN] = VIEW_ALL_ON_EACH - {"Opportunity"}
        await world.sync()
        world.org.sees[ADMIN].remove(DEALS[3])
        await world.sync()

        world.org.days = 3
        await _sync_without_an_answer_to(world, question)
        assert {deal for deal in DEALS if not world.trash.readers(deal)} == {DEALS[3]}
        world.org.days = 4
        world.org.sees[ADMIN].remove(DEALS[4])
        await world.sync()

        assert {deal for deal in DEALS if not world.trash.readers(deal)} == {*DEALS[3:5]}

    @pytest.mark.parametrize("closed", ["before it", "after it"])
    @pytest.mark.parametrize("question", [WHAT_IT_MAY, WHICH_ROLE, IN_WHICH_GROUPS])
    async def test_where_salesforce_does_not_tell_what_it_holds_it_closes_with_the_next_answer(
        self, world: HttpWorld, question: str, closed: str,
    ) -> None:
        """What the account held is known from the sync before."""
        _sees_by_shares(world)
        await world.sync()
        readers = world.trash.readers(DEALS[3])
        if closed == "before it":
            world.org.sees[ADMIN].remove(DEALS[3])

        await _sync_without_an_answer_to(world, question)
        assert world.trash.readers(DEALS[3]) == readers
        world.org.sees[ADMIN].discard(DEALS[3])
        await world.sync()

        assert world.trash.readers(DEALS[3]) == set()


# What an account that sees what is shared with it can lose. Salesforce shows it fewer records then.
LOSSES: dict[str, Callable[[Salesforce], object]] = {
    "its profile": lambda org: org.rows["User"][ADMIN].update(ProfileId="00e000000000002AAA"),
    "its role": lambda org: org.rows["User"][ADMIN].update(UserRoleId=None),
    "its role for the one above": lambda org: org.rows["User"][ADMIN].update(UserRoleId=HEAD),
    "the place of its role": lambda org: org.rows["UserRole"][SALES].update(ParentRoleId="00E000000000003AAA"),
    "its group": lambda org: org.rows["Group"][TEAM]["GroupMembers"]["records"].pop(0),
    "View All on accounts": lambda org: org.rights.update({ADMIN: TOLD_ALL}),
    "Read on contacts": lambda org: org.may_not_read[ADMIN].add("Contact"),
}


class TestWhatGoesWithALossOfItsOwnIsKept:
    """Nobody can tell then whether somebody closed it."""

    @pytest.fixture
    async def small(self, world: HttpWorld) -> HttpWorld:
        _sees_by_shares(world)
        world.org.rights[ADMIN] |= {"Account"}
        await world.sync()
        assert not world.notices()
        return world

    @pytest.mark.parametrize("sync", ["sync", "full_sync"])
    @pytest.mark.parametrize("loss", LOSSES)
    async def test_for_two_weeks(self, small: HttpWorld, loss: str, sync: str) -> None:
        before = small.state()
        LOSSES[loss](small.org)
        small.org.sees[ADMIN] -= {DEALS[3], CASE, TASK, SCAN}

        for day, closed in ((0, set()), (13, set()), (14, {DEALS[3], CASE, TASK, CASE_FILE})):
            small.org.days = day
            await getattr(small, sync)()

            now = small.state()
            assert now.keys() == before.keys()
            assert {item for item in before if now[item] != before[item]} == closed, day
            assert "View All on Case, Opportunity or View All Data (" in small.notices()
            assert ("(by " in small.notices(), "(closed since " in small.notices()) == (day < 14, day == 14), day

    async def test_then_the_account_counts_as_it_is_until_it_loses_something_again(self, small: HttpWorld) -> None:
        async def nobody_reads(day: int, *hidden: str) -> set[str]:
            """The deals without access after a sync on that day, with ``hidden`` out of sight as well."""
            small.org.days = day
            small.org.sees[ADMIN] -= {*hidden}
            await small.sync()
            return {deal for deal in DEALS if not small.trash.readers(deal)}

        LOSSES["its group"](small.org)
        assert await nobody_reads(0, DEALS[3]) == set()
        assert await nobody_reads(14) == {DEALS[3]}
        assert await nobody_reads(15, DEALS[4]) == {*DEALS[3:5]}
        LOSSES["its role"](small.org)
        assert await nobody_reads(16, DEALS[5]) == {*DEALS[3:5]}
        assert await nobody_reads(29, DEALS[6]) == {*DEALS[3:5]}
        assert await nobody_reads(30) == {*DEALS[3:7]}

    async def test_also_of_a_kind_of_which_something_was_closed_before(self, small: HttpWorld) -> None:
        """Nothing says any more which deals somebody closes, once the account may not read deals at all."""
        small.org.sees[ADMIN].remove(DEALS[3])
        await small.sync()
        small.org.days = 5
        small.org.may_not_read[ADMIN] = {"Opportunity"}

        for day, left in ((5, {*DEALS} - {DEALS[3]}), (18, {*DEALS} - {DEALS[3]}), (19, set())):
            small.org.days = day
            await small.sync()
            assert {deal for deal in DEALS if small.trash.readers(deal)} == left, day
            assert ("Read on Opportunity (by " in small.notices()) == (day < 19), day

    async def test_no_longer_where_a_clock_was_ahead_for_one_sync(self, small: HttpWorld) -> None:
        LOSSES["its group"](small.org)
        small.org.sees[ADMIN].remove(DEALS[3])
        for day, closed in ((365, False), (0, False), (13, False), (14, True)):
            small.org.days = day
            await small.sync()
            assert (not small.trash.readers(DEALS[3])) == closed, day

    async def test_what_it_gains_is_no_reason(self, small: HttpWorld) -> None:
        small.org.add("Group", "00G000000000002AAA", Name="New", DeveloperName="New", Type="Regular", GroupMembers={"records": [
            {"Id": "011000000000009AAA", "UserOrGroupId": ADMIN, "UserOrGroup": {"Email": "admin@example.com"}}]})
        small.org.sees[ADMIN].remove(DEALS[3])

        await small.sync()

        assert small.trash.readers(DEALS[3]) == set()

    @pytest.mark.parametrize("loss", ["its group", "View All on accounts"])
    @pytest.mark.parametrize("question", [WHAT_IT_MAY, IN_WHICH_GROUPS])
    async def test_also_after_a_sync_that_got_no_answer_about_it(self, small: HttpWorld, question: str, loss: str) -> None:
        before = small.state()
        await _sync_without_an_answer_to(small, question)
        LOSSES[loss](small.org)
        small.org.sees[ADMIN] -= {ACME, DEALS[3]}

        await small.sync()

        assert small.state() == before
        assert "(by " in small.notices()

    @pytest.mark.parametrize("unknown", ["Salesforce does not tell", "an earlier version did not note it"])
    async def test_also_where_it_is_not_known_what_it_held(self, small: HttpWorld, unknown: str) -> None:
        readers = small.trash.readers(DEALS[3])
        if unknown == "Salesforce does not tell":
            small.org.may_not_read[ADMIN] = {"GroupMember"}
        else:
            (noted,) = (point for point in small.trash.graph.sync_points.values() if "held" in point)
            del noted["held"]
        small.org.sees[ADMIN].remove(DEALS[3])

        for day, left in ((0, readers), (13, readers), (14, set()), (15, set())):
            small.org.days = day
            await small.sync()
            assert small.trash.readers(DEALS[3]) == left, day


# What an account without View Setup loses that Salesforce does not tell it, what goes out of its sight, and what closes.
UNTOLD: dict[str, tuple[Callable[[HttpWorld], object], set[str], set[str]]] = {
    "another role": (lambda world: LOSSES["its role for the one above"](world.org), {DEALS[3]}, {DEALS[3]}),
    "View All on cases": (
        lambda world: world.org.rights.update({ADMIN: frozenset({"ViewAllUsers"})}), {CASE, SCAN}, {CASE, CASE_FILE},
    ),
}


class TestWhatAnAccountIsNotTold:
    """Without View Setup it learns neither its role nor its "View All" on one object. Where it loses only one of these, it
    looks as if somebody had closed the records."""

    @pytest.fixture
    async def told_little(self, world: HttpWorld) -> HttpWorld:
        before = world.state()
        _told_little(world)
        await world.sync()
        assert world.state() == before
        assert "rights: View Roles and Role Hierarchy; View Setup and Configuration (by " in world.notices()
        return world

    @staticmethod
    def _changed(world: HttpWorld, before: dict[str, tuple[Any, ...]]) -> set[str]:
        """Without who reads the products, which closes as nobody can check it, and gives no sign of the rest."""
        now = world.state()
        assert now.keys() == before.keys()
        return {item for item in before if now[item] != before[item]} - {PRODUCTS}

    @pytest.mark.parametrize("sync", ["sync", "full_sync"])
    @pytest.mark.parametrize("why", UNTOLD)
    async def test_access_to_it_closes_at_once_until_it_is_seen_again(self, told_little: HttpWorld, why: str, sync: str) -> None:
        before = told_little.state()
        change, hidden, closes = UNTOLD[why]
        change(told_little)
        told_little.org.sees[ADMIN] -= hidden

        for day in (0, 1, 20):
            told_little.org.days = day
            await getattr(told_little, sync)()
            assert self._changed(told_little, before) == closes, day
        assert re.search(r"View All on (Case|Opportunity) or View All Data \(closed, 1 record", told_little.notices())

        told_little.org.sees[ADMIN] |= hidden
        await getattr(told_little, sync)()
        assert self._changed(told_little, before) == set()

    @pytest.mark.parametrize("loss", ["its group", "View All Users", "another account"])
    async def test_a_loss_it_is_told_of_keeps_the_rest_also_after_that(self, told_little: HttpWorld, loss: str) -> None:
        org = told_little.org
        org.sees[ADMIN].remove(DEALS[3])
        await told_little.sync()
        before = told_little.state()
        assert not before[DEALS[3]][3]

        if loss == "its group":
            LOSSES[loss](org)
        elif loss == "View All Users":
            org.rights[ADMIN] = frozenset()
        else:
            org.rights[REP], org.sees[REP] = org.rights[ADMIN], org.sees[ADMIN]
            told_little.sign_in(REP)
        org.sees[ADMIN].remove(DEALS[4])
        for day, closed in ((2, set()), (15, set()), (16, {DEALS[4]})):
            org.days = day
            await told_little.sync()
            assert self._changed(told_little, before) == closed, day

    async def test_with_view_all_data_it_sees_all_and_what_is_gone_goes(self, world: HttpWorld) -> None:
        world.org.rights[ADMIN] = SEES_ALL - TOLD_ALL
        await world.sync()
        before = world.state()
        world.org.set_deleted(DEALS[3], deleted=True)
        world.org.share(DEAL, REP, None)

        await world.sync()

        assert self._changed(world, before) == {DEAL, DEALS[3]}
        assert world.trash.where(DEALS[3]) == TRASH
        assert "rights: View Roles and Role Hierarchy; View Setup and Configuration (by " in world.notices()

    @pytest.mark.parametrize("sync", ["sync", "full_sync"])
    @pytest.mark.parametrize("without", sorted(TOLD_ALL))
    async def test_a_sync_goes_to_its_end_without_the_roles(self, world: HttpWorld, without: str, sync: str) -> None:
        def roles() -> dict[str, set[str]]:
            """With who is in them."""
            stored = world.trash.graph.collections[CollectionNames.ROLES.value].values()
            into = [(edge["_to"], edge["_from"]) for edge in world.trash.graph.edges[CollectionNames.PERMISSION.value]]
            return {role["name"]: {who for to, who in into if to == f"roles/{role['_key']}"} for role in stored}

        org, now, newcomer = world.org, {"SystemModstamp": world.org.now()}, "005000000000009AAA"
        before = roles()
        assert before == {"Sales": {"users/user-admin@example.com"}, "Head": set()}
        _rights(without)(world)
        org.rows["UserRole"][SALES].update(Name="Field sales", **now)
        world.trash.add_user("rep9@example.com")
        org.add("User", newcomer, Email="rep9@example.com", FirstName="A", LastName="B", IsActive=True, UserType="Standard", **now)
        org.add("Opportunity", NEW_DEAL, Name="New", StageName="Open", OwnerId=ADMIN, AccountId=ACME, Account={"Name": "Acme"},
                LastModifiedDate=org.now(), **now)
        org.share(NEW_DEAL, newcomer, "Read")

        await getattr(world, sync)()

        assert "rep9@example.com" in world.trash.readers(NEW_DEAL)
        assert roles() == before
        assert "View Roles and Role Hierarchy" in world.notices()

        _sees_all_again(world)
        await world.sync()

        assert roles().keys() == {"Field sales", "Head"}
        assert not world.notices()

    @pytest.mark.parametrize(("field", "left_out"), [("Phone", False), ("Title", True), ("LastName", True)])
    async def test_a_sync_goes_to_its_end_without_a_field_of_people(self, world: HttpWorld, field: str, left_out: bool) -> None:
        """Salesforce refuses the whole list of people for one field that is hidden from the account."""
        before = world.state()
        world.org.hidden_fields = {field}
        world.org.share(DEAL, REP, None)
        world.org.days = 1
        world.trash.add_user("rep9@example.com")
        world.org.add("User", "005000000000009AAA", Email="rep9@example.com", FirstName="A", LastName="B", IsActive=True,
                      UserType="Standard", LastModifiedDate=world.org.now())
        world.org.share(DEAL, "005000000000009AAA", "Read")

        await world.sync()

        assert 400 not in {asked.status for asked in world.org.asked if " FROM User" in asked.soql}
        assert self._changed(world, before) == {DEAL}
        assert world.trash.readers(DEAL) == {*PEOPLE.values(), "rep9@example.com"} - {PEOPLE[REP]}
        assert (f"cannot read these User fields, so they were left out: {field}" in world.notices()) == left_out


class TestAccessNobodyCanCheckEnds:
    """It would stay open for good otherwise, also to people who lost it in Salesforce since."""

    @pytest.mark.parametrize("sync", ["sync", "full_sync"])
    @pytest.mark.parametrize("less", [less for less, (_, _, closes) in LESS.items() if closes])
    async def test_after_two_weeks_and_the_first_sync_that_sees_it_opens_it_again(
        self, world: HttpWorld, less: str, sync: str,
    ) -> None:
        before = world.state()
        change, _, closes = LESS[less]
        change(world)

        for day in (0, 13):
            world.org.days = day
            await getattr(world, sync)()
            assert world.state() == before
            (told,) = set(re.findall(r"\(by (\d+ \w+ \d{4})\)", world.notices()))
        world.org.days = 14
        await getattr(world, sync)()

        now = world.state()
        assert {item for item in before if now[item] != before[item]} == closes
        assert now.keys() == before.keys()
        assert {world.trash.where(item) for item in (*DEALS, CASE, TASK, PRODUCT, DEAL_FILE, CASE_FILE)} == {LIVE}
        left = set().union(*(now[item][-1] for item in closes))
        assert left <= {"rep2@example.com" if less == "a small account" else "admin@example.com"}, "but what it sees itself"
        assert f"(closed since {told}" in world.notices()
        assert "(by " not in world.notices()
        assert "left as it was" not in world.notices()
        if CASE_FILE in closes:
            assert not now[CASE_FILE][2], "nor through the case"

        _sees_all_again(world)
        await getattr(world, sync)()

        assert world.state() == before
        assert "does not see all" not in world.notices()

    @pytest.mark.parametrize("early", [False, True], ids=["when it asks who reads what", "once it has looked"])
    @pytest.mark.parametrize("less", [less for less, (_, _, closes) in LESS.items() if closes])
    async def test_also_where_no_sync_comes_to_its_end(self, world: HttpWorld, less: str, early: bool) -> None:
        """The notice of a stopped sync names the right and the day as well. ``early``: all but the first one end there."""
        before = world.state()
        change, told, closes = LESS[less]
        if early:  # nobody has access to a lead, so only the step of the leads asks for them
            told = [right for right in told if "Lead" not in right]
        change(world)

        for day, closed in ((0, set()), (13, set()), (14, closes)):
            world.org.days = day
            await _sync_until_the_allowance_ends(world, early=early and day > 0)
            now = world.state()
            assert now.keys() == before.keys()
            # A file has a later step of its own. It takes its access from the record it is on, which nobody reads.
            on_closed = {DEAL_FILE, CASE_FILE} if early else set()
            # No sync could compare the tasks with the restriction rules for as long either, unless it gets that far now that
            # it asks no longer who reads products.
            by_rule = {TASK} if day == 14 and not early and PRODUCTS not in closes else set()
            assert {item for item in before if now[item] != before[item]} == closed - on_closed | by_rule, day
            assert not [right for right in told if right not in world.notices()], world.notices()
            assert ("(by " in world.notices(), "(closed since " in world.notices()) == (day < 14, day == 14), day

        _sees_all_again(world)
        await world.sync()
        assert world.state() == before

    async def test_also_where_the_service_goes_down_in_the_middle_of_each_sync(self, world: HttpWorld) -> None:
        """Nothing tidies up after such a sync."""
        readers = world.trash.readers(DEAL)
        _rights("Opportunity")(world)

        async def goes_down() -> None:
            raise asyncio.CancelledError
        world.org.trouble = lambda _n, asked: goes_down() if asked.soql.startswith(WHO_HAS_WHICH_ROLE) else None
        for day, left in ((0, readers), (13, readers), (14, set())):
            world.org.days = day
            with pytest.raises(asyncio.CancelledError):
                await world.sync()
            assert world.trash.readers(DEAL) == left, day

    async def test_a_store_that_does_not_list_the_failed_records_moves_no_day(
        self, world: HttpWorld, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        readers = world.trash.readers(DEAL)
        _the_store_does_not_list_what_failed(monkeypatch)
        _rights("Opportunity")(world)
        days = set()

        for day, left in ((0, readers), (7, readers), (13, readers), (14, set())):
            world.org.days = day
            await world.sync()
            assert world.trash.readers(DEAL) == left, day
            days |= set(re.findall(r"\d+ \w+ \d{4}", world.notices()))
        assert len(days) == 1

    @pytest.mark.parametrize("failed_ones_listed", [True, False])
    async def test_it_is_not_done_again_after_a_sync_that_came_to_its_end(
        self, world: HttpWorld, monkeypatch: pytest.MonkeyPatch, failed_ones_listed: bool,
    ) -> None:
        """An account can lack the right for good, and the store would be asked about all of its records each time."""
        if not failed_ones_listed:
            _the_store_does_not_list_what_failed(monkeypatch)
        asked, counted = [], _Store.keys_with_edges
        deals = {world.trash.row(deal)["_key"] for deal in DEALS}

        async def count(store: _Store, collection: str, keys: list[str], **options: Any) -> set[str]:  # noqa: ANN401
            asked.extend(deals.intersection(keys))
            return await counted(store, collection, keys, **options)
        monkeypatch.setattr(_Store, "keys_with_edges", count)
        _rights("Opportunity")(world)
        await world.sync()
        world.org.days = 14
        await world.sync()
        assert len(asked) == len(DEALS)
        world.org.days = 15
        await world.sync()

        assert len(asked) == len(DEALS)
        assert world.trash.readers(DEAL) == set()

    async def test_only_an_account_that_sees_it_starts_the_two_weeks_again(self, world: HttpWorld) -> None:
        readers = world.trash.readers(CASE)
        less = _rights("Case")
        less(world)
        await world.sync()

        world.org.days = 5  # another account that sees no more
        world.org.rights[REP] = world.org.rights[ADMIN]
        world.sign_in(REP)
        await world.sync()
        world.org.days = 10
        await _sync_without_an_answer_to(world, WHICH_ARE_SHOWN + "Case")
        assert world.trash.readers(CASE) == readers
        world.org.days = 14
        await world.sync()
        assert world.trash.readers(CASE) == set()

        _sees_all_again(world)
        await world.sync()
        world.org.days = 20
        less(world)
        for day, left in ((20, readers), (33, readers), (34, set())):
            world.org.days = day
            await world.sync()
            assert world.trash.readers(CASE) == left, day

    async def test_each_right_has_two_weeks_of_its_own(self, world: HttpWorld) -> None:
        readers = world.trash.readers(DEAL)
        _rights("Case")(world)
        await world.sync()
        world.org.days = 10
        _rights("Case", "Opportunity")(world)
        await world.sync()

        world.org.days = 14
        await world.sync()
        assert (world.trash.readers(CASE), world.trash.readers(DEAL)) == (set(), readers)
        assert re.search(r"on Case or View All Data \(closed since .*on Opportunity or View All Data \(by ", world.notices())

        world.org.days = 24
        await world.sync()
        assert world.trash.readers(DEAL) == set()

    @pytest.mark.parametrize("answer", [(503, "SERVER_UNAVAILABLE"), (400, "OPERATION_TOO_LARGE")], ids=["outage", "too much"])
    async def test_so_does_what_it_could_not_ask_about(self, world: HttpWorld, answer: tuple[int, str]) -> None:
        """A question that fails in every sync. The account sees the case, so Salesforce says who reads it, and no right is
        missing."""
        world.org.share(CASE, REP, None)
        _rights("Case")(world)
        world.org.sees[ADMIN] = {CASE}
        days = set()
        for day, left in ((0, set(PEOPLE.values())), (13, set(PEOPLE.values())), (14, set(PEOPLE.values()) - {PEOPLE[REP]})):
            world.org.days = day
            await _sync_without_an_answer_to(world, WHICH_ARE_SHOWN + "Case", *answer)
            assert world.trash.readers(CASE) == left, day
            assert "did not answer what PipesHub asks about these in each sync: Case. So" in world.notices()
            assert ("If there is no answer until " in world.notices(), "So since " in world.notices()) == (day < 14, day == 14)
            assert "does not see all" not in world.notices()
            days |= set(re.findall(r"\d+ \w+ \d{4}", world.notices()))
        assert len(days) == 1

    async def test_without_a_licence_key_a_full_sync_takes_it_out_then_and_says_no_day(self, world: HttpWorld) -> None:
        """Nobody's access is written then, and so none is closed. Who connected the source reads what is stored. As for any
        deal that a full sync does not find, what is on it goes with it."""
        world.trash.processor.skips_permission_writes = AsyncMock(return_value=True)
        _rights("Opportunity")(world)
        before = world.state()

        for day, sync, out in ((0, "full_sync", set()), (13, "full_sync", set()), (14, "sync", set()),
                               (14, "full_sync", {*DEALS, DEAL_FILE, TASK})):
            world.org.days = day
            await getattr(world, sync)()
            assert {item for item, now in world.state().items() if now != before[item]} == out, (day, sync)
            assert "View All on Opportunity or View All Data." in world.notices()
            assert not re.search(r"closed|\(by |kept as it is|everybody", world.notices()), world.notices()

    async def test_so_does_access_to_one_product(self, world: HttpWorld) -> None:
        """An earlier version gave products to each person apart."""
        world.trash.grant(PRODUCT, PEOPLE[REP])
        _rights(no="Product2")(world)
        for day, left in ((0, {PEOPLE[REP]}), (13, {PEOPLE[REP]}), (14, set())):
            world.org.days = day
            await world.sync()
            assert world.trash.readers(PRODUCT) == left, day

    async def test_a_private_file_keeps_who_it_was_shared_with_as_long(self, world: HttpWorld) -> None:
        world.org.rows["ContentDocument"][SCAN]["SharingPrivacy"] = "P"
        world.org.share_file(SCAN, REP)
        await world.sync()
        readers = {PEOPLE[REP], PEOPLE[ANOTHER_REP]}
        assert (world.trash.readers(CASE_FILE), world.trash.inherits_from(CASE_FILE)) == (readers, set())
        _rights("Case", "ViewAllUsers")(world)

        for day, left in ((0, readers), (13, readers), (14, set())):
            world.org.days = day
            await world.sync()
            assert (world.trash.readers(CASE_FILE), world.trash.inherits_from(CASE_FILE)) == (left, set()), day

        _sees_all_again(world)
        await world.sync()
        assert (world.trash.readers(CASE_FILE), world.trash.inherits_from(CASE_FILE)) == (readers, set())

    def test_the_notice_gives_the_day_for_each_right(self) -> None:
        end = int(datetime(2027, 1, 15, 23, tzinfo=timezone.utc).timestamp() * 1000)
        ends = {"Case": end, "User": end, "Task": end + DAY_MS}

        told = sees_less({"Case", "Lead"}, {"Task", "User"}, ends, {"Case"})

        assert (
            "Give the account these rights: Read on Case (closed since 15 January 2027); Read on Lead; "
            "View All Data for Task (by 16 January 2027); View All Users (by 15 January 2027). Until the day given"
        ) in told
        assert "the day given" not in sees_less({"Lead"}, set(), ends, set()), "nothing of a lead is kept"
        assert "closed" not in sees_less({"Lead"}, {"Task"}, ends, {"Case"})
        assert "View All on Case or View All Data (closed). Where" in sees_less(set(), {"Case"}, {"Case": 0}, {"Case"})

    @pytest.mark.parametrize(("cases", "told"), [
        (0, "closed"), (8, "closed, 9 record(s)"), (147, "closed, about 100 record(s)"), (151, "closed, about 200 record(s)"),
        (2770, "closed, about 3,000 record(s)"),
    ])
    def test_the_notice_says_how_many_are_closed(self, cases: int, told: str) -> None:
        """Rounded, as one that says something else is sent again at once."""
        closed = {"Case": cases, "Account": 1, "Opportunity": 50} if cases else {}

        notice = sees_less({"Task"}, {"Case", "Account"}, {"Case": 0, "Account": 0, "Task": 1}, {"Case", "Account", "Task"}, closed)

        assert f"rights: View All on Account, Case or View All Data ({told}); Access Activities (closed since 1 January 1970)." in notice


class TestWhatSalesforceClearlyTakesAwayGoesAtOnce:
    """Only what the account does not see waits. Of the rest Salesforce's answer counts, as ever."""

    async def test_from_a_person_it_sees_while_others_are_out_of_sight(self, world: HttpWorld) -> None:
        _rights("ViewAllUsers")(world)
        world.org.sees[ADMIN] = {REP}
        for person in (REP, ANOTHER_REP):
            world.org.share(DEAL, person, None)
        before = world.state()

        await world.sync()

        assert {item for item, now in world.state().items() if now != before[item]} == {DEAL}
        assert world.trash.readers(DEAL) == set(PEOPLE.values()) - {PEOPLE[REP]}

    async def test_of_a_deal_it_sees_though_it_may_not_read_accounts(self, world: HttpWorld) -> None:
        """Deals are not read then, as they hang under accounts. Who has access to them is."""
        _rights(no="Account")(world)
        world.org.share(DEAL, REP, None)
        before = world.state()

        await world.sync()

        assert {item for item, now in world.state().items() if now != before[item]} == {DEAL}
        assert world.trash.readers(DEAL) == set(PEOPLE.values()) - {PEOPLE[REP]}

    async def test_of_a_private_file_it_sees_though_not_the_people(self, world: HttpWorld) -> None:
        world.org.rows["ContentDocument"][PLAN]["SharingPrivacy"] = "P"
        for person in (REP, ANOTHER_REP):
            world.org.share_file(PLAN, person)
        await world.sync()
        assert world.trash.readers(DEAL_FILE) == {"admin@example.com", PEOPLE[REP], PEOPLE[ANOTHER_REP]}

        _rights("ViewAllUsers")(world)
        del world.org.rows["ContentDocumentLink"][f"{PLAN}-{REP}"]
        for day in (0, 14, 15):  # the file tells who reads it, also once the access of these people to records has ended
            world.org.days = day
            await world.sync()

            assert world.trash.readers(DEAL_FILE) == {"admin@example.com", PEOPLE[ANOTHER_REP]}, day
        assert world.trash.readers(DEAL) == set()

    @pytest.mark.parametrize("why", ["switched off", "frozen"])
    async def test_from_a_person_whose_own_user_it_sees_without_a_sign_in(self, world: HttpWorld, why: str) -> None:
        """Another user with the same address is out of sight, and what is stored could be the access of that one. So is a
        colleague, who keeps theirs. The store here never unlinks anybody: another step does that, and it can fail."""
        org, another, person = world.org, "005000000000009AAA", PEOPLE[REP]
        org.add("User", another, Email=person, FirstName="A", LastName="B", IsActive=True, UserType="Standard")
        org.share(DEAL, REP, None)
        org.share(DEAL, another, "Read")
        await world.sync()
        now = {"LastModifiedDate": org.now(), "SystemModstamp": org.now()}
        org.rows["User"][REP].update(now)
        await world.sync()
        before = world.state()
        linked = {u.email: u.source_user_id for u in await world.trash.processor.get_all_app_users(CONNECTOR_ID)}
        assert linked[person] == REP
        assert person in before[DEAL][3] & before[DEALS[1]][3] & before[PRODUCTS][0]

        _rights("ViewAllUsers")(world)
        org.sees[ADMIN] = org.rows["User"].keys() - {another, ANOTHER_REP}
        if why == "frozen":
            org.add("UserLogin", "0Yw000000000001AAA", UserId=REP, IsFrozen=True)
        else:
            org.rows["User"][REP].update(now, IsActive=False)

        await world.sync()

        assert "View All Users" in world.notices()
        assert world.state() == {item: (*rest, holders - {person}) for item, (*rest, holders) in before.items()}

    @pytest.mark.parametrize("sync", ["sync", "full_sync"])
    @pytest.mark.parametrize(("account", "since", "deals", "told"), [
        (lambda _world: None, "", _get_no_answer, "in each sync: Opportunity. So the access people had there was left"),
        (_sees_by_shares, WHO_READS_WHAT, _get_no_answer, "in each sync: Opportunity. So the access people had there was left"),
        (_sees_by_shares, WHO_READS_WHAT, _are_refused, "Read on Opportunity"),
    ], ids=["its step and the last look fail", "the last look fails", "the last look is refused"])
    async def test_of_a_case_while_nothing_is_said_about_deals(
        self, world: HttpWorld, account: Callable[[HttpWorld], None], since: str,
        deals: Callable[[HttpWorld, Asked], httpx.Response | None], told: str, sync: str,
    ) -> None:
        """Salesforce is asked about each kind once more before access goes. A question that fails holds back what it is
        about, and nothing else. ``since``: where the first request goes that this happens at."""
        account(world)
        await world.sync()
        for item in (CASE, DEAL):
            world.org.share(item, REP, None)
        before, started = world.state(), []

        def trouble(_n: int, asked: Asked) -> httpx.Response | None:
            if asked.path.endswith(since):
                started.append(asked)
            return deals(world, asked) if started else None
        world.org.trouble = trouble
        with contextlib.suppress(IncompleteSyncError):
            await getattr(world, sync)()

        assert [asked for asked in world.org.asked if asked.status >= 400 and asked.soql.startswith(WHICH_ARE_SHOWN + "Opportunity")]
        assert {item for item, now in world.state().items() if now != before[item]} == {CASE}
        assert world.trash.readers(CASE) == set(PEOPLE.values()) - {PEOPLE[REP]}
        assert told in world.notices()

        world.org.trouble = lambda _n, _asked: None
        world.org.may_not_read.clear()
        await world.sync()
        assert {item for item, now in world.state().items() if now != before[item]} == {CASE, DEAL}
        assert not world.notices()


async def test_the_account_of_a_seller_follows_what_it_sees_and_the_rest_ends(world: HttpWorld) -> None:
    """Salesforce tells it its rights and its groups, and neither who may read what nor any role."""
    org, before = world.org, world.state()
    _small_account(world)
    org.rights[REP], org.sees[REP] = frozenset({"ViewAllUsers"}), {ACME, *DEALS[:3], PLAN}
    await world.sync()
    org.days = 1
    org.share(DEAL, ANOTHER_REP, None)
    org.set_deleted(DEALS[1], deleted=True)

    for day, closed in ((1, set()), (13, set()), (14, {CASE, CASE_FILE, TASK, *DEALS[3:], PRODUCTS})):
        org.days = day
        await world.sync()

        assert {item for item, now in world.state().items() if now != before[item]} == {DEAL, DEALS[1], *closed}, day
        assert world.trash.readers(DEAL) == set(PEOPLE.values()) - {PEOPLE[ANOTHER_REP]}
        assert world.trash.where(DEALS[1]) == TRASH
        for right in ("Read on Lead", "Read on Product2", "View All on Case, Opportunity", "View Roles", "View Setup"):
            assert right in world.notices()
    assert set().union(*(world.trash.readers(item) for item in (CASE, TASK, *DEALS[3:]))) == set()

    _sees_all_again(world)
    await world.sync()
    assert {item for item, now in world.state().items() if now != before[item]} == {DEAL, DEALS[1]}


NEW_DEAL, NEW_PRODUCT = "006000000000013AAA", "01t000000000002AAA"
# What is new in Salesforce, and the kinds without which it cannot be stored.
NEWS = {
    NEW_DEAL: {"Opportunity", "Account"}, NEW_CASE: {"Case", "Account"}, NEW_TASK: {"Task"}, NEW_PRODUCT: {"Product2"},
    f"{NEW_PLAN}-{DEAL}": {"Opportunity"}, f"{NEW_PLAN}-{CASE}": {"Case"},
    "new@acme.example": {"Contact", "Account"}, "new@else.example": {"Lead"},
}


@pytest.mark.parametrize("no", ["Account", "Contact", "Lead", "Product2", "Opportunity", "Case", "Task"])
async def test_the_kinds_it_may_read_go_on(world: HttpWorld, no: str) -> None:
    """A query for one kind that also asks for another one is refused as a whole."""
    org, now = world.org, {"LastModifiedDate": world.org.now(), "SystemModstamp": world.org.now()}
    acme = {"AccountId": ACME, "Account": {"Name": "Acme"}}
    org.add("Opportunity", NEW_DEAL, Name="New", StageName="Open", OwnerId=ADMIN, **acme, **now)
    org.add("Case", NEW_CASE, CaseNumber="00002", Subject="Noise", Status="New", **acme, **now)
    org.add("Task", NEW_TASK, Subject="Visit", Status="Open", WhatId=DEAL, What={"Type": "Opportunity"}, **now)
    org.add("Product2", NEW_PRODUCT, Name="Valve", ProductCode="P-2", IsActive=True, **now)
    org.add("Contact", "003000000000002AAA", LastName="New", Email="new@acme.example", **acme, **now)
    org.add("Lead", "00Q000000000002AAA", LastName="New", Email="new@else.example", ConvertedDate="2027-01-01",
            ConvertedContactId="003000000000002AAA", **now)
    org.add_file(NEW_PLAN, "noise.pdf", DEAL, "Opportunity")
    org.add("ContentDocumentLink", f"{NEW_PLAN}-{CASE}", ContentDocumentId=NEW_PLAN, LinkedEntityId=CASE,
            LinkedEntity={"Type": "Case"})
    org.rows["ContentVersion"][f"068{NEW_PLAN[3:]}"].update(now)
    _rights(no=no)(world)

    await world.sync()

    people = {row.get("email") for row in world.trash.graph.collections[CollectionNames.PEOPLE.value].values()}
    came = {item for item in NEWS if item in people or world.trash.where(item) == LIVE}
    assert came == {item for item, needs in NEWS.items() if no not in needs}
    assert _read(no) in world.notices()
    assert "could not be read" not in world.notices()
    if no != "Lead":
        lead = next(e for e in world.trash.graph.edges[CollectionNames.LEAD.value] if e["externalId"] == "00Q000000000002AAA")
        assert lead["endTime"], "it was converted, whether the contact made of it may be read or not"


async def test_the_posts_it_may_not_list_hold_up_nothing_else(world: HttpWorld) -> None:
    """Salesforce refuses each query with posts in it to an account without View All Data. It quotes the whole query first."""
    org, now = world.org, {"LastModifiedDate": world.org.now(), "SystemModstamp": world.org.now()}
    org.add("Opportunity", NEW_DEAL, Name="New", StageName="Open", OwnerId=ADMIN, AccountId=ACME, Account={"Name": "Acme"}, **now)
    org.rows["Case"][CASE].update(Subject="Leaking valve", **now)
    _rights()(world)

    await world.sync()

    refusals = [asked.soql for asked in org.asked if asked.status == 400 and re.search("FROM Feed(Item|Comment)", asked.soql)]
    assert {re.search(r"FROM (\w+)", query)[1] for query in refusals} == {"FeedItem", "FeedComment"}
    assert world.trash.where(NEW_DEAL) == LIVE
    assert world.trash.row(CASE)["recordName"] == "Leaking valve"
    (notice,) = (call.args[0].message for call in world.connector._notify.await_args_list)
    assert notice == f"The sync finished, but:\n- {CHATTER_NEEDS_VIEW_ALL}"


async def test_view_all_on_each_object_does_for_view_all_data(world: HttpWorld) -> None:
    """Nothing is out of sight, so nothing is told, and what is gone goes."""
    before = world.state()
    _rights()(world)
    world.org.set_deleted(DEALS[3], deleted=True)

    await world.sync()

    assert "does not see all" not in world.notices()
    assert world.trash.where(DEALS[3]) == TRASH
    assert {item for item, now in world.state().items() if now != before[item]} == {DEALS[3]}


@pytest.mark.parametrize("account", [lambda _world: None, _rights(), _sees_by_shares], ids=["admin", "view all on each", "by shares"])
async def test_what_is_really_gone_still_goes(world: HttpWorld, account: Callable[[HttpWorld], None]) -> None:
    account(world)
    world.org.set_deleted(DEALS[3], deleted=True)
    world.org.share(DEALS[4], REP, None)
    world.org.share(ACME, REP, None)

    await world.sync()

    assert world.trash.where(DEALS[3]) == TRASH
    assert world.trash.readers(DEALS[4]) == set(PEOPLE.values()) - {PEOPLE[REP]}
    assert world.trash.group_readers(ACME) == set(PEOPLE.values()) - {PEOPLE[REP]}
    assert world.trash.readers(DEAL) == set(PEOPLE.values()), "the nearest one that nobody touched"


async def test_nothing_goes_by_a_list_that_salesforce_cut_short(world: HttpWorld) -> None:
    """The delete log names a record, and whether it is still gone is asked: part of that answer is none."""
    world.org.set_deleted(DEALS[3], deleted=True)
    cut: list[Asked] = []

    def trouble(_n: int, asked: Asked) -> httpx.Response | None:
        if not re.match(r"SELECT Id FROM Opportunity WHERE .*\bId IN ", asked.soql):
            return None
        cut.append(asked)
        return httpx.Response(200, json={"records": [], "done": False, "totalSize": 1})
    world.org.trouble = trouble
    with contextlib.suppress(IncompleteSyncError):
        await world.sync()
    assert (bool(cut), world.trash.where(DEALS[3]) == TRASH) == (True, False)

    world.org.trouble = lambda _n, _asked: None
    await world.sync()
    assert world.trash.where(DEALS[3]) == TRASH


class TestWhatIsDeletedIsNotOutOfSight:
    """Both are missing from Salesforce's answers. Its delete log tells the two apart."""

    @pytest.mark.parametrize("hours_behind", [0, 3], ids=["log up to date", "log behind"])
    @pytest.mark.parametrize("emptied", [False, True], ids=["in the bin", "bin emptied"])
    async def test_it_goes_and_nobody_hears_of_a_missing_right(self, world: HttpWorld, emptied: bool, hours_behind: int) -> None:
        _sees_by_shares(world)
        await world.sync()
        world.org.bin_emptied = emptied
        world.org.log_lag = timedelta(hours=hours_behind)
        world.org.set_deleted(DEALS[3], deleted=True)

        await world.sync()
        if hours_behind:
            assert world.trash.where(DEALS[3]) == LIVE
            assert not world.notices()
            world.org.days = 1
            await world.sync()

        assert world.trash.where(DEALS[3]) == TRASH
        assert not world.notices()
        for world.org.days in (2, 3):
            await world.sync()
            assert not world.notices()
        assert not [asked for asked in world.org.asked if DEALS[3][:15] in asked.soql], "nor asked about for two weeks"

    @pytest.mark.parametrize("back", [14, 20], ids=["the log reaches back", "it does not"])
    async def test_of_a_smaller_account_the_log_names_what_it_saw(self, world: HttpWorld, back: int) -> None:
        """One that was out of its sight already ends like the rest, and goes once the account sees all of them again."""
        before = world.state()
        _rights("Opportunity", "Case")(world)
        world.org.sees[ADMIN] = {*DEALS[:3]}
        world.org.share(DEAL, REP, None)
        world.org.share(DEALS[4], REP, None)  # not visible, so not known
        for deal in DEALS[2:4]:
            world.org.set_deleted(deal, deleted=True)

        await world.sync()

        now = world.state()
        assert {item for item in before if now[item] != before[item]} == {DEAL, DEALS[2]}
        assert world.trash.readers(DEAL) == set(PEOPLE.values()) - {PEOPLE[REP]}
        assert [world.trash.where(deal) for deal in DEALS[2:4]] == [TRASH, LIVE]

        for world.org.days in (7, 14):
            await world.sync()
        assert (world.trash.where(DEALS[3]), world.trash.readers(DEALS[3])) == (LIVE, set())
        world.org.days = back
        _sees_all_again(world)
        await world.sync()
        assert world.trash.where(DEALS[3]) == TRASH
        listed = [asked for asked in world.org.asked if asked.soql == WHICH_ARE_SHOWN + "Opportunity"]
        assert bool(listed) == (back > 15), "which a large org is to be spared"

    async def test_it_goes_with_the_right_back_also_after_a_sync_that_did_not_read_everything(self, world: HttpWorld) -> None:
        """The log does not name to the account what it does not see, so it is read again from where that began."""
        _rights("Opportunity")(world)
        world.org.sees[ADMIN] = {*DEALS[:3]}
        await world.sync()
        world.org.days = 2
        world.org.set_deleted(DEALS[5], deleted=True)
        await world.sync()
        world.org.days = 3
        world.org.trouble = lambda _n, asked: refused(503, "SERVER_UNAVAILABLE") if " FROM Lead" in asked.soql else None
        with pytest.raises(IncompleteSyncError):
            await world.sync()
        world.org.trouble = lambda _n, _asked: None
        assert world.trash.where(DEALS[5]) == LIVE

        world.org.days = 5
        _sees_all_again(world)
        await world.sync()

        assert world.trash.where(DEALS[5]) == TRASH

    async def test_deletions_go_on_after_a_full_sync(self, world: HttpWorld) -> None:
        """Such a sync clears the checkpoints of the delete log."""
        _rights("Opportunity")(world)
        world.org.sees[ADMIN] = {*DEALS[1:]}
        await world.full_sync()
        world.org.days = 1
        world.org.set_deleted(DEALS[3], deleted=True)
        before = world.state()

        await world.sync()

        assert world.trash.where(DEALS[3]) == TRASH
        assert {item for item, now in world.state().items() if now != before[item]} == {DEALS[3]}

    async def test_what_is_no_longer_in_the_log_either_is_gone_for_an_account_that_sees_all_by_right(self, world: HttpWorld) -> None:
        _rights()(world)
        world.org.purge(DEALS[3])

        await world.sync()

        assert not world.notices()
        assert world.trash.readers(DEALS[3]) == set()

    async def test_a_file_taken_off_a_record_it_sees_goes(self, world: HttpWorld) -> None:
        world.org.add_file(NEW_PLAN, "noise.pdf", CASE, "Case")
        world.org.rows["ContentVersion"][f"068{NEW_PLAN[3:]}"].update(SystemModstamp=world.org.now())
        await world.sync()
        before = world.state()
        _rights("Opportunity")(world)
        world.org.sees[ADMIN] = {*DEALS[1:]}
        del world.org.rows["ContentDocumentLink"][f"{SCAN}-{CASE}"]

        await world.sync()

        assert world.trash.where(CASE_FILE) == TRASH
        assert {item for item, now in world.state().items() if now != before[item]} == {CASE_FILE}, "not the one on the deal"

    async def test_a_file_stays_while_it_is_not_known_whether_the_account_sees_its_record(self, world: HttpWorld) -> None:
        """No delete log names files. One that is gone is only missing from the lists, as it would be if the account had lost
        the record it is on."""
        world.org.add_file(NEW_PLAN, "noise.pdf", DEAL, "Opportunity")  # one that is there all the time
        world.org.rows["ContentVersion"][f"068{NEW_PLAN[3:]}"].update(SystemModstamp=world.org.now())
        _sees_by_shares(world)
        await world.sync()
        for file in (PLAN, SCAN):
            world.org.purge(file)
        before, looks = world.state(), itertools.count(1)
        world.org.trouble = lambda _n, asked: (
            refused(503, "SERVER_UNAVAILABLE") if asked.soql.startswith(WHICH_ARE_SHOWN + "Case") and next(looks) > 1 else None
        )

        await world.sync()

        assert 503 in {asked.status for asked in world.org.asked}
        assert {item for item, now in world.state().items() if now != before[item]} == {DEAL_FILE}, "not the one on the case"
        world.org.trouble = lambda _n, _asked: None
        await world.sync()
        assert {item for item, now in world.state().items() if now != before[item]} == {DEAL_FILE, CASE_FILE}


def _only_what_changed_this_hour(world: HttpWorld) -> None:
    """A filter of the connector's settings."""
    since = int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp() * 1000)
    world.config.values[CONFIG]["filters"] = {"sync": {"values": {
        "modified": {"operator": "is_after", "type": "datetime", "value": {"start": since, "end": None}},
    }}}


class TestTheCleanUpAfterAFullSync:
    """It unlinks what the sync did not write. What the account does not see is noted as kept."""

    async def test_it_runs_though_another_kind_may_not_be_read(self, world: HttpWorld) -> None:
        _rights(no="Product2")(world)
        _only_what_changed_this_hour(world)
        world.org.rows["Opportunity"][DEAL]["LastModifiedDate"] = world.org.now()
        before = world.state()

        await world.full_sync()

        out = {item for item, now in world.state().items() if now != before[item]}
        assert out == {*DEALS[1:], CASE, CASE_FILE}
        assert set().union(*(world.trash.readers(item) | world.trash.inherits_from(item) for item in out)) == set()

    async def test_a_narrower_filter_takes_out_the_deals_it_sees(self, world: HttpWorld) -> None:
        for deal in DEALS[6:]:
            world.org.rows["Opportunity"][deal]["LastModifiedDate"] = world.org.now()
        _only_what_changed_this_hour(world)
        _rights("Opportunity")(world)
        world.org.sees[ADMIN] = {*DEALS[2:]}
        before = world.state()

        await world.full_sync()

        outside = {*DEALS[2:6], CASE}
        assert {deal for deal in DEALS if world.state()[deal] != before[deal]} == {*DEALS[2:6]}
        assert set().union(*(world.trash.readers(item) | world.trash.inherits_from(item) for item in outside)) == set()

    @pytest.mark.parametrize("rights", ["without Query All Files", "not told"])
    async def test_a_narrower_filter_takes_out_the_files_outside_it(self, world: HttpWorld, rights: str) -> None:
        """A file goes with the record it is on, and one on an account by its own dates. The list leaves out those of other
        people for the first account: theirs are kept where the filter asks for them."""
        org, now = world.org, {"LastModifiedDate": world.org.now(), "SystemModstamp": world.org.now()}
        on_a_deal, old, new = (f"06900000000000{n}AAA" for n in (3, 4, 5))
        for document, record, kind in ((on_a_deal, DEALS[3], "Opportunity"), (old, ACME, "Account"), (new, ACME, "Account")):
            org.add_file(document, f"{document}.pdf", record, kind, owner=ANOTHER_REP)
            org.rows["ContentVersion"][f"068{document[3:]}"].update(now if document == new else {"SystemModstamp": org.now()})
        for kind, record in (("Opportunity", DEAL), ("Case", CASE)):
            org.rows[kind][record].update(now)
        await world.sync()
        before = world.state()
        assert {before[f"{document}-{ACME}"][2] for document in (old, new)} == {frozenset({ACME})}, "read by who reads it"
        _only_what_changed_this_hour(world)
        if rights == "not told":
            org.trouble = lambda _n, asked: refused(400, "INVALID_FIELD") if asked.soql.startswith(WHAT_IT_MAY) else None
        else:
            _rights()(world)

        await world.full_sync()

        listed = {asked.status for asked in org.asked if asked.soql.startswith(WHAT_IT_MAY)}
        assert listed == ({400} if rights == "not told" else {200})
        assert {item for item, then in before.items() if world.state()[item] != then} == {
            *DEALS[1:], f"{on_a_deal}-{DEALS[3]}", f"{old}-{ACME}",
        }
        assert world.trash.readers(f"{old}-{ACME}") | world.trash.inherits_from(f"{old}-{ACME}") == set()

    @pytest.mark.parametrize(("untold", "takes_out"), [({1}, False), ({2}, False), ({1, 2}, False), ({}, True)],
                             ids=["at its start", "at its end", "at both", "to this account"])
    async def test_where_salesforce_does_not_tell_its_rights(self, world: HttpWorld, untold: set[int], takes_out: bool) -> None:
        """Then nobody knows what the account had in between. Not where it is never told, as it lacks View Setup."""
        _only_what_changed_this_hour(world)
        world.org.rows["Case"][CASE].update(LastModifiedDate=world.org.now(), SystemModstamp=world.org.now())
        before, times = world.state(), itertools.count(1)
        if not untold:
            world.org.rights[ADMIN] -= {"ViewSetup"}
        world.org.trouble = lambda _n, asked: (
            refused(400, "MALFORMED_QUERY") if asked.soql.startswith(WHAT_IT_WAS_GIVEN) and next(times) in untold else None
        )

        await world.full_sync()

        assert next(times) == 3
        out = {item for item, now in world.state().items() if now != before[item]}
        assert out == ({*DEALS, DEAL_FILE, TASK} if takes_out else set())
        assert ("View Setup and Configuration" in world.notices(), RIGHTS_CHANGED in world.notices()) == (not untold, False)

    async def test_it_runs_also_where_the_sign_in_does_not_name_the_account(self, world: HttpWorld) -> None:
        """One that was stored before its identity was kept."""
        world.sign_in(ADMIN)
        del world.config.values[CONFIG]["credentials"]["id"]
        _only_what_changed_this_hour(world)
        world.org.rows["Opportunity"][DEAL]["LastModifiedDate"] = world.org.now()
        before = world.state()

        await world.full_sync()

        assert {deal for deal in DEALS if world.state()[deal] != before[deal]} == {*DEALS[1:]}

    async def test_what_hangs_on_a_record_out_of_sight_stays_on_it(self, world: HttpWorld) -> None:
        now = {"LastModifiedDate": world.org.now(), "SystemModstamp": world.org.now()}
        world.org.add("Task", NEW_TASK, Subject="Visit", Status="Open", WhatId=CASE, What={"Type": "Case"}, **now)
        await world.sync()
        before = world.state()
        assert world.trash.row(NEW_TASK)["externalParentId"] == CASE

        for less in (_licence_without_cases, _rights("Case")):
            less(world)
            await world.full_sync()
            assert {item: (before[item], now) for item, now in world.state().items() if now != before[item]} == {}
            assert world.trash.row(NEW_TASK)["externalParentId"] == CASE


# What the account has when a sync begins, and what is left of it later in that sync.
TAKEN: dict[str, tuple[Callable[[HttpWorld], None], Callable[[HttpWorld], None]]] = {
    "View All Data": (_sees_all_again, _rights(*VIEW_ALL_ON_EACH)),
    "View All on each object": (_rights(), _rights(*VIEW_ALL_ON_EACH)),
    "Read on cases": (_sees_all_again, _rights(no="Case")),
    "its group": (_in_its_group, _out_of_its_group),
}
# How many requests later it has that back, if it does.
FOR_A_WHILE = 8


# A file whose record is not shown any more once the file is listed: stored where nobody reads it. And the same file once a
# full sync that read everything has taken it out.
ON_NO_RECORD = (LIVE, "org-1-files", frozenset({"org-1-files"}), frozenset())
TAKEN_OUT = (LIVE, "org-1-files", frozenset(), frozenset())


async def _with_a_change_on_the_way(
    world: HttpWorld, sync: str, before: Callable[[HttpWorld], None], change: Callable[[HttpWorld], None],
    *, start: int = 1, back_after: int | None = None,
) -> AsyncIterator[Asked]:
    """One sync after the other, with the ``change`` at request number ``start``, then three later, and so on: the request, once
    the sync has ended. Each after one that saw everything, so that nothing is kept for an earlier loss. ``back_after``: it is
    taken back after so many requests, and each request is in one of these times."""
    for n in itertools.count(start, back_after or 3):
        before(world)
        await world.sync()
        changes = {n: change, **({n + back_after: before} if back_after else {})}
        world.org.trouble = lambda at, _asked, changes=changes: changes[at](world) if at in changes else None
        with contextlib.suppress(HTTPException, IncompleteSyncError):
            await getattr(world, sync)()
        world.org.trouble = lambda _n, _asked: None
        if len(world.org.asked) < n:
            return  # there was no such request
        yield world.org.asked[n - 1]


@EVERY_THIRD
@pytest.mark.parametrize("sync", ["sync", "full_sync"])
@pytest.mark.parametrize("taken", TAKEN)
async def test_what_it_loses_while_a_sync_runs_takes_nothing_away(world: HttpWorld, taken: str, sync: str, start: int) -> None:
    """A sync of a large org runs for hours. Whatever step it happens in, neither that sync nor the next one may read it as
    records deleted and access taken away."""
    has, left = TAKEN[taken]
    has(world)
    await world.sync()
    before, wrong, stopped = world.state(), {}, 0
    async for at in _with_a_change_on_the_way(world, sync, has, left, start=start):
        after = world.state()
        stopped += "sync stopped, the account lost a right" in world.notices()

        await world.sync()

        later = world.state()
        lost = {item for item in before if not after.get(item) == later.get(item) == before[item]}
        more = {kept for state in (after, later) for item, kept in state.items() if item not in before}
        if lost or more - {ON_NO_RECORD, TAKEN_OUT} or "does not see all" not in world.notices():
            wrong[at.path, at.soql[:80]] = (lost, more, world.notices())
    assert not wrong
    assert bool(stopped) == (taken != "its group")

    _sees_all_again(world)
    await world.full_sync()
    state = world.state()
    assert {item: state[item] for item in before} == before
    assert ON_NO_RECORD not in state.values()
    await world.sync()
    assert "does not see all" not in world.notices()


@pytest.mark.parametrize("taken", TAKEN)
async def test_what_it_lacks_for_a_while_in_a_full_sync_is_not_taken_out(world: HttpWorld, taken: str) -> None:
    """The steps that run in that time do not find it, and it is there again when the sync looks once more at its end."""
    has, left = TAKEN[taken]
    has(world)
    await world.sync()
    before, wrong, told = world.state(), {}, 0
    async for at in _with_a_change_on_the_way(world, "full_sync", has, left, back_after=FOR_A_WHILE):
        told += RIGHTS_CHANGED in world.notices()
        has(world)
        await world.sync()
        now = world.state()
        lost = {item for item in before if now.get(item) != before[item]}
        if lost or "does not see all" in world.notices():
            wrong[at.path, at.soql[:80]] = (lost, world.notices())
    assert not wrong
    assert told


@pytest.mark.parametrize("first", [True, False], ids=["the first sync", "a full sync"])
async def test_what_it_was_not_shown_for_a_while_comes_with_the_next_sync(monkeypatch: pytest.MonkeyPatch, first: bool) -> None:
    world = await HttpWorld(monkeypatch).start()
    if not first:
        await world.sync()
        assert world.trash.where(NEW_CASE) is None
    _meanwhile(world.org)

    def for_a_while(_n: int, asked: Asked) -> None:
        if asked.soql.startswith(OPPORTUNITY_SOQL[:40]):
            _rights(*VIEW_ALL_ON_EACH)(world)
        elif " FROM ContentVersion" in asked.soql:
            world.org.rights[ADMIN] = SEES_ALL
    world.org.trouble = for_a_while
    await (world.sync() if first else world.full_sync())
    world.org.trouble = lambda _n, _asked: None
    assert world.org.rights[ADMIN] == SEES_ALL
    assert RIGHTS_CHANGED in world.notices()
    assert (world.trash.where(NEW_CASE), world.trash.where(DEAL)) == (None, None if first else LIVE)

    await world.sync()

    assert {world.trash.where(item) for item in (*DEALS[:3], *DEALS[4:], CASE, TASK, DEAL_FILE, CASE_FILE, NEW_CASE, NEW_TASK)} == {LIVE}
    assert world.trash.row(NEW_TASK)["externalParentId"] == NEW_CASE
    assert RIGHTS_CHANGED not in world.notices()


@pytest.mark.parametrize("sync", ["sync", "full_sync"])
@pytest.mark.parametrize(("less", "sees"), [
    (_rights(no="Case"), "deals"), (_rights("Case"), "deals"), (_rights(no="Opportunity"), "cases"),
    (_rights("Opportunity"), "cases"), (_rights(*VIEW_ALL_ON_EACH), ""), (_small_account, ""),
], ids=["no Read on cases", "no View All on cases", "no Read on deals", "no View All on deals", "nothing", "a small account"])
async def test_with_the_right_back_what_was_missed_comes_and_then_it_is_quiet(
    world: HttpWorld, less: Callable[[HttpWorld], None], sees: str, sync: str,
) -> None:
    await world.sync()
    quiet = len(world.org.asked)
    less(world)
    await getattr(world, sync)()
    for world.org.days in (1, 3):
        if world.org.days == 1:
            _meanwhile(world.org)
        await getattr(world, sync)()
        assert world.trash.where(NEW_CASE) is (LIVE if sees == "cases" else None), "there is something to catch up with"

    world.org.days = 6
    _sees_all_again(world)
    await world.sync()

    assert [world.trash.where(item) for item in (NEW_CASE, NEW_TASK, f"{NEW_PLAN}-{NEW_CASE}")] == [LIVE] * 3
    assert world.trash.row(NEW_TASK)["externalParentId"] == NEW_CASE
    assert world.trash.row(NEW_TASK)["externalGroupId"] == ACME
    assert world.trash.inherits_from(f"{NEW_PLAN}-{NEW_CASE}") == {NEW_CASE}
    sold_in = {(edge["_from"], edge["_to"]) for edge in world.trash.graph.edges[CollectionNames.SOLD_IN.value]}
    assert tuple(f"records/{world.trash.row(item)['_key']}" for item in (PRODUCT, DEALS[1])) in sold_in
    assert world.trash.readers(DEAL) == set(PEOPLE.values()) - {PEOPLE[REP]}, "and access is followed again"
    if (sees, sync) == ("deals", "full_sync"):
        assert world.state()[DEALS[3]] == (LIVE, ACME, frozenset(), frozenset()), "the clean-up after the first one took it out"
    else:
        assert world.trash.where(DEALS[3]) == TRASH
    assert {world.trash.where(item) for item in (*DEALS[:3], *DEALS[4:], CASE, TASK, PRODUCT, DEAL_FILE, CASE_FILE)} == {LIVE}
    assert "does not see all" not in world.notices()

    await world.sync()
    assert not world.notices()
    world.org.days = 7  # each sync reads the last few minutes again
    await world.sync()
    await world.sync()
    assert len(world.org.asked) <= quiet + 1, "nothing is read in full again and again: the links of files may fill one page more"


def _meanwhile(org: Salesforce) -> None:
    """What changes in Salesforce while the connector cannot see it."""
    org.add("Case", NEW_CASE, CaseNumber="00002", Subject="Noise", Status="New", AccountId=ACME, Account={"Name": "Acme"},
            LastModifiedDate=org.now(), SystemModstamp=org.now())
    org.add("Task", NEW_TASK, Subject="Visit", Status="Open", WhatId=NEW_CASE, What={"Type": "Case"},
            LastModifiedDate=org.now(), SystemModstamp=org.now())
    org.add("OpportunityLineItem", "00k000000000002AAA", OpportunityId=DEALS[1], Product2Id=PRODUCT,
            Product2={"Id": PRODUCT, "Name": "Pump"}, Quantity=1.0, UnitPrice=5.0, TotalPrice=5.0,
            LastModifiedDate=org.now(), SystemModstamp=org.now())
    org.add_file(NEW_PLAN, "noise.pdf", NEW_CASE, "Case")
    org.rows["ContentVersion"][f"068{NEW_PLAN[3:]}"].update(SystemModstamp=org.now())
    for person in PEOPLE:
        org.share(NEW_CASE, person, "Read")
    org.share(DEAL, REP, None)
    org.set_deleted(DEALS[3], deleted=True)


AMOUNT = "opportunity.amount"


@pytest.mark.parametrize(("sync", "before", "after"), [
    ("sync", set(), {AMOUNT}), ("full_sync", set(), {AMOUNT}), ("sync", {AMOUNT}, set()),
], ids=["hidden-sync", "hidden-full_sync", "shown again-sync"])
@pytest.mark.parametrize("how", ["before it looks", "while it runs"])
async def test_what_comes_into_sight_again_shows_the_fields_that_people_may_see_now(
    world: HttpWorld, how: str, sync: str, before: set[str], after: set[str],
) -> None:
    """While somebody may not see the amount of a deal, no record shows it, whether the account sees that deal or not. What
    people may see again comes back once it does: the syncs in between had nothing to write the deals with."""
    org, hidden, every_field = world.org, before, world.connector._field_rights

    async def rights(api_version: str, sobject: str, **how: bool) -> tuple[frozenset[str], frozenset[str]]:
        await every_field(api_version, sobject, **how)
        asked = {AMOUNT} if sobject == "Opportunity" else set()
        return frozenset(asked), frozenset(asked & hidden)
    world.connector._field_rights = rights

    def amounts() -> set[float | None]:
        stored = world.trash.graph.collections[CollectionNames.DEALS.value]
        return {stored[world.trash.row(deal)["_key"]].get("amount") for deal in DEALS}
    for deal in DEALS:
        org.rows["Opportunity"][deal].update(Amount=50000.0, LastModifiedDate=org.now(), SystemModstamp=org.now())
    _sees_by_shares(world)
    await world.sync()
    shown = amounts()
    assert shown == ({None} if before else {50000.0})

    def out_of_sight(_n: int, asked: Asked) -> None:
        if how == "before it looks" or asked.path.endswith(WHO_READS_WHAT):
            org.sees[ADMIN] -= {*DEALS}
    for org.days in (1, 2, 3):
        if org.days == 2:
            hidden = after
        org.trouble = out_of_sight
        await getattr(world, sync)()
        org.trouble = lambda _n, _asked: None
        assert amounts() == ({None} if hidden else shown)

    org.days = 19
    org.sees[ADMIN] |= {*DEALS}
    await world.sync()

    assert amounts() == ({None} if after else {50000.0})


async def test_an_edit_it_was_not_shown_comes_later_also_where_the_last_look_failed(world: HttpWorld) -> None:
    """The deal is out of sight when its step reads, and the sync ends without having been told so."""
    org = world.org
    _sees_by_shares(world)
    await world.sync()
    org.days = 1
    org.rows["Opportunity"][DEAL].update(Name="A bigger deal", LastModifiedDate=org.now(), SystemModstamp=org.now())
    org.days = 2

    def meanwhile(_n: int, asked: Asked) -> httpx.Response | None:
        if asked.soql.startswith(OPPORTUNITY_SOQL[:40]):
            org.sees[ADMIN].discard(DEAL)
        elif DEAL not in org.sees[ADMIN] and asked.soql.startswith(WHICH_ARE_SHOWN + "Opportunity"):
            return refused(503, "SERVER_UNAVAILABLE")
        return None
    org.trouble = meanwhile
    with contextlib.suppress(IncompleteSyncError):
        await world.sync()
    assert 503 in {asked.status for asked in org.asked}
    assert world.trash.row(DEAL)["recordName"] != "A bigger deal"

    org.trouble = lambda _n, _asked: None
    org.sees[ADMIN].add(DEAL)
    await world.sync()

    assert world.trash.row(DEAL)["recordName"] == "A bigger deal"


async def test_a_person_who_came_while_people_were_out_of_sight_comes_with_the_right(world: HttpWorld) -> None:
    newcomer = "005000000000009AAA"
    _rights("ViewAllUsers")(world)
    world.trash.add_user("rep9@example.com")
    world.org.add("User", newcomer, Email="rep9@example.com", FirstName="A", LastName="B", IsActive=True, UserType="Standard")
    for record in (ACME, CASE, TASK, *DEALS):
        world.org.share(record, newcomer, "Read")
    await world.sync()
    assert "rep9@example.com" not in world.trash.readers(DEAL)

    _rights()(world)
    await world.sync()

    assert "rep9@example.com" in world.trash.readers(DEAL)


async def test_an_edited_task_stays_with_the_deal_the_account_does_not_see(world: HttpWorld) -> None:
    """Salesforce does not name the deal then; only its id is left."""
    for less in (_rights("Opportunity"), _rights(no="Opportunity")):
        less(world)
        subject = f"Call at {world.org.now()}"
        world.org.rows["Task"][TASK].update(Subject=subject, LastModifiedDate=world.org.now(), SystemModstamp=world.org.now())

        await world.sync()

        row = world.trash.row(TASK)
        assert (row["recordName"], row["externalParentId"], row["externalGroupId"]) == (subject, DEAL, ACME)


async def test_an_outage_while_it_looks_is_not_a_missing_right(world: HttpWorld) -> None:
    """What it asked about is not taken as gone, and nobody is told to give a right."""
    _rights("Case")(world)
    world.org.sees[ADMIN] = {CASE}
    world.org.share(CASE, REP, None)
    before = world.state()

    await _sync_without_an_answer_to(world, WHICH_ARE_SHOWN + "Case")

    assert world.state() == before
    assert "does not see all" not in world.notices()
    await world.sync()
    assert world.trash.readers(CASE) == set(PEOPLE.values()) - {PEOPLE[REP]}


async def test_a_kind_its_licence_lacks_is_found_out_also_where_that_step_fails(world: HttpWorld) -> None:
    """The account holds View All Data, so nothing else says that it may not read cases, and nobody would seem to."""
    before = world.state()
    _licence_without_cases(world)
    world.org.trouble = lambda _n, asked: (
        refused(503, "SERVER_UNAVAILABLE") if " FROM Case " in asked.soql and " LIMIT 1" not in asked.soql else None
    )

    with pytest.raises(IncompleteSyncError):
        await world.sync()

    assert 503 in {asked.status for asked in world.org.asked}
    assert world.state() == before
    assert "Read on Case (by " in world.notices()


async def test_a_first_sync_with_a_small_account_brings_what_it_sees(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing is stored that it could not see, so there is nothing to miss but what it may not read at all, and nobody has
    access that could end."""
    world = HttpWorld(monkeypatch)
    _small_account(world)
    await world.start()

    for day in (0, 1, 20):
        world.org.days = day
        await world.sync()

        assert world.trash.where(DEAL) == LIVE
        assert world.trash.where(DEALS[1]) is None
        assert "Give the account these rights: Read on Lead, Product2; " in world.notices()
        assert not re.search(r"another account|\(by |closed|everybody", world.notices()), world.notices()
