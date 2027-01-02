"""What the client under the connector's requests sends again, what it sends once, and when it asks no more (session.py).

The client is the connector's own, over a Salesforce behind HTTP (``salesforce_http_world.py``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest

from app.connectors.core.base.token_service.oauth_service import (
    RefreshTokenInvalidError,
)
from app.connectors.sources.salesforce.api_errors import (
    NO_ANSWER,
    SIGN_IN_NOT_RENEWED,
    TIMED_OUT,
    RequestUnanswered,
)
from app.connectors.sources.salesforce.session import SignIn, asks_no_more, patient
from app.sources.client.http.http_request import HTTPRequest
from tests.support.log_capture import assert_not_logged
from tests.unit.connectors.sources.salesforce_http_world import (
    ADMIN,
    HttpWorld,
    day_spent,
    refused,
    too_many_at_once,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.connectors.sources.salesforce.session import SalesforceSession

API = "https://acme.my.salesforce.com/services/data/v59.0"
QUERY = {"method": "GET", "url": "/services/data/v59.0/query/?q=SELECT+Id+FROM+Case", "referenceId": "cases"}


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> HttpWorld:
    world = await HttpWorld(monkeypatch).start()
    world.org.asked.clear()
    return world


@pytest.fixture
def session(world: HttpWorld) -> SalesforceSession:
    return world.connector._session


def _query() -> HTTPRequest:
    return HTTPRequest(method="GET", url=f"{API}/query", headers={}, query_params={"q": "SELECT Id FROM Case"})


def _post(body: dict[str, Any], path: str = "composite") -> HTTPRequest:
    return HTTPRequest(method="POST", url=f"{API}/{path}", headers={}, body=body)


def _always(fault: Callable[[], Any]) -> Callable[..., Any]:
    return lambda _n, _asked: fault()


class TestWhatIsSentAgain:
    @pytest.mark.parametrize("fault", [
        lambda: httpx.ReadError("gone"), lambda: httpx.ReadTimeout("slow"), lambda: httpx.Response(503), too_many_at_once,
        lambda: refused(401, "INVALID_SESSION_ID"),
    ], ids=["connection lost", "slow", "503", "busy", "session ended"])
    @pytest.mark.parametrize("request_", [
        lambda: _post({"Subject": "Call"}, "sobjects/Task"),
        lambda: _post({"compositeRequest": [QUERY, {**QUERY, "method": "POST"}]}),
        lambda: _post({"compositeRequest": []}),
        lambda: HTTPRequest(method="DELETE", url=f"{API}/sobjects/Task/00T000000000001AAA", headers={}),
    ], ids=["create", "composite that creates", "composite of nothing", "delete"])
    async def test_what_may_change_something_is_sent_once(
        self, world: HttpWorld, session: SalesforceSession, request_: Callable[[], HTTPRequest], fault: Callable[[], Any],
    ) -> None:
        world.org.trouble = _always(fault)

        with patient(session), contextlib.suppress(httpx.HTTPError):
            await session.execute(request_())

        assert len(world.org.asked) == 1

    async def test_a_composite_of_queries_only_reads(self, world: HttpWorld, session: SalesforceSession) -> None:
        world.org.trouble = lambda n, _asked: httpx.ReadError("gone") if n == 1 else None

        with patient(session):
            answer = await session.execute(_post({"compositeRequest": [QUERY]}))

        assert [asked.path.rpartition("/")[2] for asked in world.org.asked] == ["composite"] * 2
        assert [part["httpStatusCode"] for part in answer.json()["compositeResponse"]] == [200]

    @pytest.mark.parametrize(("fault", "sent", "code"), [
        (lambda: httpx.ConnectError("gone"), 6, NO_ANSWER), (lambda: httpx.ReadTimeout("slow"), 2, TIMED_OUT),
    ], ids=["no connection", "slow"])
    async def test_a_sync_gives_up_on_one_after_some_tries(
        self, world: HttpWorld, session: SalesforceSession, fault: Callable[[], Any], sent: int, code: str,
    ) -> None:
        """A request that ran into its time limit may take as long again, so it gets one more."""
        world.org.trouble = _always(fault)

        with patient(session), pytest.raises(RequestUnanswered) as raised:
            await session.execute(_query())

        assert (len(world.org.asked), raised.value.code) == (sent, code)

    async def test_who_waits_for_one_record_gets_one_more_try(self, world: HttpWorld, session: SalesforceSession) -> None:
        world.org.trouble = _always(lambda: httpx.ConnectError("gone"))

        for asked in (2, 4, 6, 8):
            with pytest.raises(RequestUnanswered):
                await session.execute(_query())
            assert len(world.org.asked) == asked, "one record's trouble is not the next one's"

    async def test_an_error_that_stays_is_salesforces_own_answer(self, world: HttpWorld, session: SalesforceSession) -> None:
        world.org.trouble = _always(lambda: refused(503, "SERVER_UNAVAILABLE", "maintenance"))

        with patient(session):
            answer = await session.execute(_query())

        assert (answer.status, len(world.org.asked)) == (503, 6)
        assert "maintenance" in answer.text()

    @pytest.mark.parametrize("answer", [
        lambda: refused(400, "MALFORMED_QUERY"), lambda: refused(403, "INSUFFICIENT_ACCESS"), lambda: refused(404, "NOT_FOUND"),
        day_spent, lambda: refused(503, "REQUEST_LIMIT_EXCEEDED", "You have exceeded the hourly limit for this user."),
    ], ids=["bad query", "no access", "not found", "day spent", "chatter's hour spent"])
    async def test_a_refusal_that_stays_is_not_asked_again(
        self, world: HttpWorld, session: SalesforceSession, answer: Callable[[], httpx.Response],
    ) -> None:
        world.org.trouble = _always(answer)

        with patient(session):
            got = await session.execute(_query())

        assert (got.status, len(world.org.asked)) == (answer().status_code, 1)

    def test_the_connector_waits_between_its_tries_but_not_for_ever(self, world: HttpWorld) -> None:
        assert world.declared.max_retries >= 3
        assert world.declared.base_delay >= 1
        assert world.declared.max_retries * world.declared.max_delay <= 180  # seconds


class TestWhenASyncAsksNoMore:
    async def test_after_the_days_allowance_is_used_up_nothing_is_sent(self, world: HttpWorld, session: SalesforceSession) -> None:
        world.org.trouble = _always(day_spent)

        with patient(session):
            assert not asks_no_more()
            answers = [await session.execute(_query()) for _ in range(20)]
            assert asks_no_more()

        assert [answer.status for answer in answers] == [403] * 20
        assert len(world.org.asked) == 1

    async def test_after_three_requests_in_a_row_without_an_answer(self, world: HttpWorld, session: SalesforceSession) -> None:
        world.org.trouble = _always(lambda: httpx.ConnectError("gone"))

        with patient(session):
            for _ in range(20):
                with pytest.raises(RequestUnanswered):
                    await session.execute(_query())

        assert len(world.org.asked) == 6 + 1 + 1, "all tries for the first, and one each to see whether the line is back"

    async def test_one_answer_in_between_starts_the_count_again(self, world: HttpWorld, session: SalesforceSession) -> None:
        down = [True] * 7 + [False] + [True] * 7 + [False] * 5
        world.org.trouble = lambda _n, _asked: httpx.ConnectError("gone") if down.pop(0) else None

        with patient(session):
            for served in (False, False, True, False, False, True):
                if served:
                    assert (await session.execute(_query())).status == 200
                else:
                    with pytest.raises(RequestUnanswered):
                        await session.execute(_query())

    async def test_chatters_hourly_limit_is_not_the_end_of_it(self, world: HttpWorld, session: SalesforceSession) -> None:
        """Every other request still works."""
        world.org.trouble = lambda n, _asked: refused(503, "REQUEST_LIMIT_EXCEEDED", "hourly limit") if n < 5 else None

        with patient(session):
            assert [(await session.execute(_query())).status for _ in range(5)] == [503] * 4 + [200]

    async def test_the_next_sync_asks_again(self, world: HttpWorld, session: SalesforceSession) -> None:
        world.org.trouble = lambda n, _asked: day_spent() if n == 1 else None

        for status in (403, 200):
            with patient(session):
                assert (await session.execute(_query())).status == status

    async def test_a_person_is_not_held_up_by_the_sync(self, world: HttpWorld, session: SalesforceSession) -> None:
        world.org.trouble = lambda n, _asked: day_spent() if n == 1 else None

        with patient(session):
            await session.execute(_query())
        assert (await session.execute(_query())).status == 200


class TestTheSignIn:
    async def test_requests_refused_together_renew_it_once(self, world: HttpWorld, session: SalesforceSession) -> None:
        world.org.sessions.clear()

        with patient(session):
            answers = await asyncio.gather(*(session.execute(_query()) for _ in range(20)))

        assert [answer.status for answer in answers] == [200] * 20
        assert (world.renewals, len(world.org.asked)) == (1, 40)

    async def test_one_renewed_elsewhere_is_taken_over(self, world: HttpWorld, session: SalesforceSession) -> None:
        world.sign_in(ADMIN)

        assert (await session.execute(_query())).status == 200
        assert world.renewals == 0
        assert session.sign_in.token == world.token

    async def test_one_that_cannot_be_renewed_is_not_sent_again_in_that_sync(
        self, world: HttpWorld, session: SalesforceSession,
    ) -> None:
        world.org.sessions.clear()
        world.renewal_fails = RefreshTokenInvalidError("expired access/refresh token")

        with patient(session):
            answers = [await session.execute(_query()) for _ in range(20)]

        assert [answer.status for answer in answers] == [401] * 20
        assert (world.renewals, len(world.org.asked)) == (1, 1)

    async def test_settings_that_cannot_be_read_are_not_taken_for_signed_out(
        self, world: HttpWorld, session: SalesforceSession,
    ) -> None:
        world.org.sessions.clear()
        world.config.get_config = AsyncMock(side_effect=ConnectionError("store down"))

        with patient(session), pytest.raises(RequestUnanswered) as raised:
            await session.execute(_query())

        assert raised.value.code == SIGN_IN_NOT_RENEWED
        assert world.renewals == 0

    async def test_no_secret_is_logged(self, world: HttpWorld, session: SalesforceSession, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG)
        ended = world.token
        world.org.sessions.clear()
        world.renewal_fails = httpx.ConnectError("no route to login.salesforce.com?refresh_token=the-refresh-token")

        with patient(session), pytest.raises(RequestUnanswered):
            await session.execute(_query())

        assert_not_logged(caplog.records, ended, "the-refresh-token")

    @pytest.mark.parametrize(("identity", "ids"), [
        ("https://login.salesforce.com/id/00D000000000001AAA/005000000000001AAA", ("00D000000000001", "005000000000001")),
        ("https://acme--uat.sandbox.my.salesforce.com/id/00D000000000001AAA/005000000000001AAA/", ("00D000000000001", "005000000000001")),
        ("https://login.salesforce.com/id", (None, None)),
        (None, (None, None)),
        (7, (None, None)),
    ])
    def test_whose_it_is_follows_from_its_identity_url(self, identity: object, ids: tuple[str | None, str | None]) -> None:
        sign_in = SignIn.stored_in({"credentials": {"access_token": "t", "id": identity}})

        assert (sign_in.token, sign_in.org_id, sign_in.user_id) == ("t", *ids)
        assert "'t'" not in repr(sign_in)

    @pytest.mark.parametrize("config", [None, {}, {"credentials": None}, {"credentials": {"access_token": ""}}])
    def test_signed_out_there_is_none(self, config: dict[str, Any] | None) -> None:
        assert SignIn.stored_in(config) == SignIn()
