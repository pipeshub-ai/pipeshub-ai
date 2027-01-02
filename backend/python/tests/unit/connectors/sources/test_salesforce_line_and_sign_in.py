"""A sync of Salesforce survives a lost connection, a slow answer and a renewed sign-in, and ends where nothing can answer.

The whole connector runs over a Salesforce behind HTTP (``salesforce_http_world.py``). A fault is met at each request of a
sync in turn, as no step may be the one that cannot stand it.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from fastapi import HTTPException

from app.connectors.core.base.token_service.oauth_service import (
    RefreshTokenInvalidError,
)
from tests.unit.connectors.sources.salesforce_http_world import (
    ADMIN,
    ANOTHER_ORG,
    CASE,
    CASE_FILE,
    DEAL_FILE,
    DEALS,
    PRODUCT,
    REP,
    SEES_ALL,
    TASK,
    Asked,
    HttpWorld,
    Renewals,
    day_spent,
    refused,
    too_many_at_once,
)

if TYPE_CHECKING:
    from collections.abc import Callable

# The access step asks for five people at a time: what is under way when Salesforce says no cannot be called back.
UNDER_WAY = 5


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> HttpWorld:
    return await HttpWorld(monkeypatch).start()


class _Calm:
    """A first sync that nothing disturbs."""

    def __init__(self, world: HttpWorld) -> None:
        self.asked = list(world.org.asked)
        self.sent = len(self.asked)
        self.state = world.state()

    def place(self, wanted: Callable[[Asked], bool]) -> int:
        """The number of the first request that is ``wanted``."""
        return next(n for n, asked in enumerate(self.asked, 1) if wanted(asked))


@pytest.fixture
async def calm() -> _Calm:
    with pytest.MonkeyPatch.context() as patched:  # its own, so that ``world`` keeps its patches
        world = await HttpWorld(patched).start()
        await world.sync()
    assert not world.notices()
    return _Calm(world)


def _once(n: int, fault: Callable[[], Any]) -> Callable[[int, Asked], Any]:
    return lambda at, _asked: fault() if at == n else None


def _from(n: int, fault: Callable[[], Any]) -> Callable[[int, Asked], Any]:
    return lambda at, _asked: fault() if at >= n else None


class TestTheSessionEnds:
    """Renewing a sign-in ends the session before it: Salesforce answers 401 to whatever still uses that one."""

    @pytest.mark.parametrize(("renewed_elsewhere", "renewals"), [(True, 0), (False, 1)], ids=["renewed elsewhere", "ended"])
    async def test_at_any_request_the_sync_goes_on_with_the_new_one(
        self, monkeypatch: pytest.MonkeyPatch, calm: _Calm, renewed_elsewhere: bool, renewals: int,
    ) -> None:
        wrong, together = {}, 0
        for n in range(1, calm.sent + 1):
            world = await HttpWorld(monkeypatch).start()
            world.org.trouble = _once(n, lambda w=world: w.sign_in(ADMIN) if renewed_elsewhere else w.org.sessions.clear())

            await world.sync()

            again = [asked for asked in world.org.asked if asked.status == 401]
            together = max(together, len(again))
            found = (world.state() == calm.state, world.notices(), world.renewals, len(world.org.asked) - len(again))
            if found != (True, "", renewals, calm.sent) or not again:
                wrong[n] = (calm.asked[n - 1], len(again), found)

        assert not wrong
        assert together > 1, "requests sent together were refused together, and still renewed it once"

    @pytest.mark.parametrize("keeps_refresh_token", [True, False], ids=["refresh token kept", "refresh token rotated"])
    async def test_at_any_request_the_sync_goes_on_over_the_planned_renewal(
        self, monkeypatch: pytest.MonkeyPatch, calm: _Calm, keeps_refresh_token: bool,
    ) -> None:
        """Nothing is read beside it: a read takes the new session up, also for the sync."""
        wrong = {}
        for n in range(1, calm.sent + 1):
            world = await HttpWorld(monkeypatch).start()
            renewals = Renewals(world, monkeypatch, keeps_refresh_token=keeps_refresh_token)
            world.org.trouble = _once(n, renewals.begin)

            await world.sync()
            await renewals.end()

            found = (world.state() == calm.state, world.notices(), world.renewals, renewals.met)
            if found != (True, "", 1, True):
                wrong[n] = (calm.asked[n - 1], found)
        assert not wrong

    @pytest.mark.parametrize("keeps_refresh_token", [True, False], ids=["refresh token kept", "refresh token rotated"])
    async def test_at_any_request_of_ten_reads_the_planned_renewal_is_the_only_one_and_all_are_answered(
        self, world: HttpWorld, monkeypatch: pytest.MonkeyPatch, keeps_refresh_token: bool,
    ) -> None:
        await world.sync()

        async def read_ten() -> list[Any]:
            world.org.asked.clear()
            reads = [*map(world.read, (DEALS[0], DEALS[1], CASE, TASK, DEAL_FILE)),
                     *map(world.index, (DEALS[2], DEALS[3], PRODUCT, CASE, CASE_FILE))]
            return await asyncio.gather(*reads, return_exceptions=True)

        await read_ten()
        sent, wrong, together = len(world.org.asked), {}, 0
        for n in range(sent + 1):
            world.renewals = 0
            renewals = Renewals(world, monkeypatch, keeps_refresh_token=keeps_refresh_token)
            world.org.trouble = _once(n, renewals.begin)
            if not n:
                await renewals.begin()  # before the first of them

            contents = await read_ten()
            await renewals.end()

            together = max(together, [asked.status for asked in world.org.asked].count(401))
            failed = [content for content in contents if not isinstance(content, bytes)]
            if (failed, world.renewals, renewals.met) != ([], 1, True):
                wrong[n] = (failed, world.renewals, renewals.met)
        assert not wrong
        assert together > 5, "most of the ten were refused together"

    async def test_one_that_cannot_be_renewed_ends_the_sync_at_once(self, monkeypatch: pytest.MonkeyPatch, calm: _Calm) -> None:
        wrong = {}
        for n in range(1, calm.sent + 1):
            world = await HttpWorld(monkeypatch).start()
            world.renewal_fails = RefreshTokenInvalidError("expired access/refresh token")
            world.org.trouble = _once(n, world.org.sessions.clear)

            with pytest.raises(HTTPException) as raised:
                await world.sync()

            later = len(world.org.asked) - n
            told = "needs to be reconnected" in world.notices()
            if (raised.value.status_code, world.renewals, told) != (409, 1, True) or later >= UNDER_WAY:
                wrong[n] = (calm.asked[n - 1], raised.value.status_code, world.renewals, world.notices(), later)
        assert not wrong

    async def test_it_goes_on_once_somebody_signed_in_again(self, world: HttpWorld, calm: _Calm) -> None:
        world.renewal_fails = RefreshTokenInvalidError("expired access/refresh token")
        world.org.sessions.clear()
        for _ in range(2):
            with pytest.raises(HTTPException):
                await world.sync()
            assert len(world.org.asked) == 1

        world.sign_in(ADMIN)
        await world.sync()

        assert world.state() == calm.state

    async def test_a_new_session_that_salesforce_refuses_too_is_not_renewed_again(self, world: HttpWorld) -> None:
        world.org.trouble = lambda _n, _asked: refused(401, "INVALID_SESSION_ID", "Session expired or invalid")

        with pytest.raises(HTTPException):
            await world.sync()

        assert (len(world.org.asked), world.renewals) == (2, 1)
        assert "needs to be reconnected" in world.notices()

    async def test_a_token_endpoint_that_does_not_answer_once_is_asked_again(self, world: HttpWorld, calm: _Calm) -> None:
        """An outage there is not a refused sign-in."""
        world.org.sessions.clear()
        renew, faults = world._renew, [httpx.ConnectError("gone")]

        async def unsteady(*args: object) -> None:
            world.renewal_fails = faults.pop() if faults else None
            await renew(*args)
        world.refresh_service.refresh_now = unsteady

        await world.sync()

        assert (world.renewals, world.state()) == (2, calm.state)

    async def test_while_the_token_endpoint_is_down_nobody_is_told_to_sign_in_again(self, world: HttpWorld) -> None:
        world.org.sessions.clear()
        world.renewal_fails = httpx.ConnectError("gone")

        with pytest.raises(HTTPException) as raised:
            await world.sync()

        assert raised.value.status_code == 502
        assert "could not renew it just now" in world.notices()
        assert "reconnect" not in world.notices()
        assert world.renewals <= 8


FAULTS: dict[str, Callable[[], Any]] = {
    "no connection": lambda: httpx.ConnectError("gone"),
    "connection lost": lambda: httpx.ReadError("gone"),
    "connection closed": lambda: httpx.RemoteProtocolError("Server disconnected without sending a response."),
    "slow answer": lambda: httpx.ReadTimeout("slow"),
    "slow query": lambda: refused(400, "QUERY_TIMEOUT", "Your query request was running for too long."),
    "500": lambda: refused(500, "UNKNOWN_EXCEPTION"),
    "502": lambda: httpx.Response(502),
    "503": lambda: refused(503, "SERVER_UNAVAILABLE"),
    "504": lambda: httpx.Response(504),
    "busy": too_many_at_once,
}
PLACES: dict[str, Callable[[Asked], bool]] = {
    "the people": lambda asked: " FROM User" in asked.soql,
    "the fields of an object": lambda asked: asked.path.endswith("/describe"),
    "the third page of the deals": lambda asked: asked.path.endswith("-10"),
    "what a person may see": lambda asked: asked.path.endswith("/composite"),
}


class TestTheLineDrops:
    async def test_at_any_request_the_sync_goes_on_where_it_was(self, monkeypatch: pytest.MonkeyPatch, calm: _Calm) -> None:
        wrong = {}
        for n in range(1, calm.sent + 1):
            world = await HttpWorld(monkeypatch).start()
            world.org.trouble = _once(n, FAULTS["no connection"])

            await world.sync()

            found = (world.state() == calm.state, world.notices(), len(world.org.asked))
            if found != (True, "", calm.sent + 1):
                wrong[n] = (calm.asked[n - 1], found)
        assert not wrong

    @pytest.mark.parametrize("fault", FAULTS)
    async def test_each_passing_fault_is_asked_past(self, monkeypatch: pytest.MonkeyPatch, calm: _Calm, fault: str) -> None:
        wrong = {}
        for name, wanted in PLACES.items():
            world = await HttpWorld(monkeypatch).start()
            n = calm.place(wanted)
            world.org.trouble = _once(n, FAULTS[fault])

            await world.sync()

            found = (world.state() == calm.state, world.notices(), len(world.org.asked))
            if found != (True, "", calm.sent + 1):
                wrong[name] = (n, found)
        assert not wrong

    @pytest.mark.parametrize("fault", ["no connection", "slow answer", "503", "busy"])
    async def test_one_that_stays_ends_the_sync_soon_and_the_next_one_takes_up_the_rest(
        self, monkeypatch: pytest.MonkeyPatch, calm: _Calm, fault: str,
    ) -> None:
        wrong = {}
        for name, wanted in PLACES.items():
            world = await HttpWorld(monkeypatch).start()
            n = calm.place(wanted)
            world.org.trouble = _from(n, FAULTS[fault])

            with pytest.raises(Exception):  # noqa: B017 -- an HTTPException, or that the run is incomplete
                await world.sync()
            tries, told = len(world.org.asked) - n + 1, world.notices()
            world.org.trouble = lambda _n, _asked: None
            await world.sync()

            # Six tries for each request under way; after that the rest of the sync asks no more.
            if world.state() != calm.state or tries > 6 * UNDER_WAY + 2 or not told or "reconnect" in told:
                wrong[name] = (n, tries, told, world.state() == calm.state)
        assert not wrong

    async def test_salesforce_being_busy_is_not_told_as_the_daily_limit(self, world: HttpWorld) -> None:
        world.org.trouble = _from(1, too_many_at_once)

        with pytest.raises(HTTPException):
            await world.sync()

        assert "sync paused, Salesforce is busy" in world.notices()
        assert "24 hours" not in world.notices()


class TestTheDaysAllowanceIsUsedUp:
    async def test_at_any_request_nothing_more_is_asked(self, monkeypatch: pytest.MonkeyPatch, calm: _Calm) -> None:
        wrong = {}
        for n in range(1, calm.sent + 1):
            world = await HttpWorld(monkeypatch).start()
            world.org.trouble = _from(n, day_spent)

            with pytest.raises(HTTPException) as raised:
                await world.sync()
            later, told = len(world.org.asked) - n, world.notices()
            world.org.trouble = lambda _n, _asked: None
            await world.sync()

            if (
                raised.value.status_code != 429 or later >= UNDER_WAY or world.state() != calm.state
                or "sync paused, Salesforce API limit reached" not in told
            ):
                wrong[n] = (calm.asked[n - 1], raised.value.status_code, later, told, world.state() == calm.state)
        assert not wrong


class TestAnotherAccount:
    async def test_the_next_sync_reads_salesforce_with_it(self, world: HttpWorld) -> None:
        """Nobody has to turn the connector off and on for it."""
        await world.sync()
        before = world.state()
        world.org.rights[REP] = SEES_ALL

        world.sign_in(REP)
        await world.sync()

        assert world.org.asked
        assert {asked.token for asked in world.org.asked} == {world.token}
        assert world.state() == before
        assert "another account than before" in world.notices()
        await world.sync()
        assert not world.notices(), "told once"

    async def test_of_another_org_it_is_refused_before_anything_is_asked(self, world: HttpWorld) -> None:
        """None of the stored records exists there, so all of them would go."""
        await world.sync()
        before = world.state()
        world.org.rights[REP] = SEES_ALL

        world.sign_in(REP, ANOTHER_ORG)
        with pytest.raises(HTTPException) as raised:
            await world.sync()

        assert (raised.value.status_code, world.org.asked) == (409, [])
        assert "is signed in to another Salesforce org" in world.notices()
        assert world.state() == before
        world.sign_in(ADMIN)
        world.org.share(DEALS[0], REP, None)
        await world.sync()
        assert "rep2@example.com" in before[DEALS[0]][3]
        assert "rep2@example.com" not in world.state()[DEALS[0]][3], "the first org is followed again"

    @pytest.mark.parametrize("path", ["/query", "/query/"], ids=["before a list", "before its next page"])
    async def test_signed_in_with_during_a_sync_it_is_left_to_the_next(self, world: HttpWorld, path: str) -> None:
        """One sync reads as one account: what the other one does not see would read as deleted, and Salesforce does not
        go on for it with a list of the first one."""
        await world.sync()
        before = world.state()
        world.org.rights[REP] = SEES_ALL

        def sign_in_and_end_the_old_session(n: int, asked: Asked) -> None:
            if n > 4 and path in f"{asked.path}?" and world.token == asked.token:
                world.sign_in(REP)
                world.org.sessions = {world.token: REP}
        world.org.trouble = sign_in_and_end_the_old_session
        with pytest.raises(HTTPException):
            await world.sync()

        assert world.token not in {asked.token for asked in world.org.asked}
        assert "sync stopped, another account signed in" in world.notices()
        assert world.state() == before
        world.org.trouble = lambda _n, _asked: None
        await world.sync()
        assert {asked.token for asked in world.org.asked} == {world.token}
        assert world.state() == before

    async def test_the_account_of_before_signed_in_again_is_no_news(self, world: HttpWorld) -> None:
        await world.sync()

        world.sign_in(ADMIN)
        await world.sync()

        assert {asked.token for asked in world.org.asked} == {world.token}
        assert (world.renewals, world.notices()) == (0, "")
