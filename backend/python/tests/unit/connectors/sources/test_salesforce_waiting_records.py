"""A record that cannot be read now for a reason that is not its own waits for it, and one that failed for it comes back.

The whole connector runs over a Salesforce behind HTTP (``salesforce_http_world.py``). Where it matters what the indexer
makes of the answer, its own record handler fetches the record from the connector over HTTP.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest
from aiohttp import web
from fastapi import HTTPException

from app.config.constants.arangodb import ProgressStatus
from app.connectors.api.router import refuse_connector_state
from app.connectors.core.base.connector.stream_purpose import streaming_for_indexing
from app.connectors.core.base.error.stream_errors import (
    SOURCE_PAUSED_SCOPE_CONNECTOR,
    SOURCE_PAUSED_SCOPE_HEADER,
    SOURCE_WAIT_HEADER,
    connector_not_ready,
    map_source_status,
)
from app.connectors.core.base.token_service.oauth_service import (
    RefreshTokenInvalidError,
)
from app.connectors.sources.salesforce import record_waits
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from app.utils.user_errors import (
    SOURCE_UNAVAILABLE,
    for_synced_item,
    rate_limited_gave_up,
)
from tests.unit.connectors.sources.salesforce_http_world import (
    ADMIN,
    CASE,
    CONNECTOR_ID,
    DEAL,
    DEAL_FILE,
    DEALS,
    REP,
    SEES_ALL,
    TASK,
    VIEW_ALL_ON_EACH,
    HttpWorld,
    day_spent,
    refused,
    too_many_at_once,
)
from tests.unit.services.messaging.spool_support import serve  # noqa: F401
from tests.unit.services.messaging.test_rate_limited_records import Setup, _run

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

HOUR_MS = 3600 * 1000
FAILED, QUEUED = ProgressStatus.FAILED.value, ProgressStatus.QUEUED.value
HANDLER = "app.services.messaging.kafka.handlers.record"


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> HttpWorld:
    """Everything is synced and indexed."""
    world = await HttpWorld(monkeypatch).start()
    await world.sync()
    world.trash.settle()
    return world


def _every_request(fault: Callable[[], Any]) -> Callable[[HttpWorld], None]:
    def happens(world: HttpWorld) -> None:
        world.org.trouble = lambda _n, _asked: fault()
    return happens


def _the_sign_in_is_refused(world: HttpWorld) -> None:
    world.org.sessions.clear()
    world.renewal_fails = RefreshTokenInvalidError("expired access/refresh token")


def _it_cannot_be_renewed_now(world: HttpWorld) -> None:
    world.org.sessions.clear()
    world.renewal_fails = httpx.ConnectError("gone")


def _deals_may_not_be_read(world: HttpWorld) -> None:
    world.org.rights[ADMIN] = VIEW_ALL_ON_EACH - {"Opportunity"}
    world.org.may_not_read[ADMIN] = {"Opportunity"}


def _put_right(world: HttpWorld) -> None:
    """The fault is over, and somebody signed in again."""
    world.org.trouble = lambda _n, _asked: None
    world.renewal_fails = None
    world.org.may_not_read.clear()
    world.org.rights[ADMIN] = SEES_ALL
    world.sign_in(ADMIN)


# What happens, the status a person who opens the record gets, and words of the reason.
NO_API = "may not use Salesforce's API now"
CAUSES: dict[str, tuple[Callable[[HttpWorld], None], int, str]] = {
    "the account may not use the API": (_every_request(lambda: refused(403, "API_DISABLED_FOR_ORG")), 403, NO_API),
    "the API is off for the org": (_every_request(lambda: refused(403, "API_CURRENTLY_DISABLED")), 403, NO_API),
    "the day's allowance is used up": (_every_request(day_spent), 429, "used up the API requests it may make in 24 hours"),
    "Salesforce is busy": (_every_request(too_many_at_once), 429, "is busy with other long requests of your org"),
    "the sign-in is refused": (_the_sign_in_is_refused, 409, "The connection to Salesforce has expired or been revoked."),
    "the sign-in cannot be renewed now": (_it_cannot_be_renewed_now, 502, "could not renew it just now"),
    "there is no line to Salesforce": (_every_request(lambda: httpx.ConnectError("gone")), 502, "ould not reach Salesforce"),
    "Salesforce is down": (_every_request(lambda: refused(503, "SERVER_UNAVAILABLE")), 502, "ould not reach Salesforce"),
}
# Of these Salesforce says itself that PipesHub asks too much, and the indexer has words of its own for that.
TOO_MUCH = {"the day's allowance is used up", "Salesforce is busy"}
ITEMS = pytest.mark.parametrize("item", [DEAL, DEAL_FILE], ids=["deal", "file"])
EACH = pytest.mark.parametrize("cause", CAUSES)


class TestWhatTheIndexerIsTold:
    @ITEMS
    @EACH
    async def test_to_wait_and_why_while_a_person_hears_it_at_once(self, world: HttpWorld, cause: str, item: str) -> None:
        happens, status, words = CAUSES[cause]
        happens(world)

        with pytest.raises(HTTPException) as told:
            await world.index(item)
        with pytest.raises(HTTPException) as shown:
            await world.read(item)

        assert (told.value.status_code, words in told.value.detail) == (429, True), told.value.detail
        assert 60 <= int(told.value.headers["Retry-After"]) <= 3600
        assert (shown.value.status_code, words in shown.value.detail) == (status, True), shown.value.detail
        assert SOURCE_WAIT_HEADER not in (shown.value.headers or {})
        _put_right(world)
        assert await world.index(item)

    async def test_a_kind_the_account_may_not_read(self, world: HttpWorld) -> None:
        """Salesforce answers that it does not know the object. The record is not what is wrong."""
        _deals_may_not_be_read(world)

        with pytest.raises(HTTPException) as told:
            await world.index(DEAL)
        with pytest.raises(HTTPException) as shown:
            await world.read(DEAL)

        assert (told.value.status_code, shown.value.status_code) == (429, 422)
        for answer in (told.value, shown.value):
            assert "may not read this kind of item" in answer.detail
            assert "SELECT" not in answer.detail
        assert await world.index(CASE), "the cases go on"

    async def test_a_deal_or_file_the_new_account_does_not_see(self, world: HttpWorld) -> None:
        """Before a sync has told the admins that it sees less, they may have signed in with the wrong one."""
        world.sign_in(REP)
        world.org.trouble = lambda _n, asked: refused(404, "NOT_FOUND") if asked.path.endswith("/VersionData") else None

        for item in (DEAL, DEAL_FILE):
            with pytest.raises(HTTPException) as told:
                await world.index(item)
            assert told.value.status_code == 429
            words = "did not find this file for the connected user" if item == DEAL_FILE else "does not show this item to the account"
            assert words in told.value.detail

    async def test_the_days_allowance_holds_up_every_record_of_the_connector(self, world: HttpWorld) -> None:
        world.org.trouble = lambda _n, _asked: day_spent()

        with pytest.raises(HTTPException) as told:
            await world.index(DEAL)

        assert told.value.headers[SOURCE_PAUSED_SCOPE_HEADER] == SOURCE_PAUSED_SCOPE_CONNECTOR

    @pytest.mark.parametrize("happens", [
        _the_sign_in_is_refused, _deals_may_not_be_read, CAUSES["the account may not use the API"][0],
    ], ids=["sign-in", "kind", "no API"])
    async def test_thousands_that_wait_for_one_thing_do_not_all_ask(
        self, world: HttpWorld, happens: Callable[[HttpWorld], None],
    ) -> None:
        happens(world)
        world.org.asked.clear()
        reasons = set()
        for deal in DEALS:
            with pytest.raises(HTTPException) as told:
                await world.index(deal)
            reasons.add(told.value.detail)

        assert len(world.org.asked) <= 3
        assert len(reasons) == 1
        _put_right(world)
        assert await world.index(DEALS[1]), "another sign-in is asked at once"

    async def test_a_session_that_ended_is_no_reason_to_wait(self, world: HttpWorld) -> None:
        """The planned renewal ends the session before it, also in the middle of indexing."""
        for item in (DEAL, DEAL_FILE, CASE):
            world.sign_in(ADMIN)
            assert await world.index(item)
            world.org.sessions.clear()
            assert await world.index(item)
        assert world.renewals == 3


class TestTheRecordsOwnFault:
    @pytest.mark.parametrize(("answer", "status"), [
        (lambda: refused(404, "NOT_FOUND"), 404), (lambda: refused(403, "INSUFFICIENT_ACCESS"), 403),
        (lambda: refused(400, "UNKNOWN_EXCEPTION"), 422),
    ], ids=["gone", "no right to this file", "broken"])
    async def test_it_fails_at_once_and_stays_failed(
        self, world: HttpWorld, answer: Callable[[], httpx.Response], status: int,
    ) -> None:
        world.org.trouble = lambda _n, asked: answer() if asked.path.endswith("/VersionData") else None

        with pytest.raises(HTTPException) as told:
            await world.index(DEAL_FILE)

        assert told.value.status_code == status
        _fail(world, DEAL_FILE, told.value.detail)
        for _ in range(2):
            await world.sync()
            assert world.trash.row(DEAL_FILE)["indexingStatus"] == FAILED

    async def test_a_deal_that_is_gone_says_so(self, world: HttpWorld) -> None:
        world.org.rows["Opportunity"].pop(DEAL)

        with pytest.raises(HTTPException) as told:
            await world.index(DEAL)

        assert told.value.status_code == 404
        assert "It was deleted there, or that account may not read it." in told.value.detail

    @pytest.mark.parametrize("reason", [
        "This file from Salesforce is password-protected, so we can't read it and it isn't searchable.",
        "We couldn't read this file from Salesforce. It may be damaged or in a format we can't open, so it isn't searchable.",
    ], ids=["password", "damaged"])
    async def test_what_the_parser_refused_never_comes_back_by_itself(self, world: HttpWorld, reason: str) -> None:
        _before_this_version(world)
        _fail(world, DEAL_FILE, reason)

        for _ in range(2):
            await world.sync()

        assert world.trash.row(DEAL_FILE)["indexingStatus"] == FAILED


class _Indexer:
    """The indexer's record handler. It fetches from the connector, over HTTP, as it does in production."""

    def __init__(self, world: HttpWorld, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world, self.setup, self.hours = world, Setup(), 0
        monkeypatch.setenv("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", "3600")
        monkeypatch.delenv("INDEXING_RATE_LIMIT_MAX_DEFER_SECONDS", raising=False)
        monkeypatch.setattr(f"{HANDLER}.generate_jwt", AsyncMock(return_value="jwt"))
        monkeypatch.setattr(f"{HANDLER}.get_epoch_timestamp_in_ms", self.now)
        self.setup.handler.event_processor.on_event = self._parsed
        self.setup.graph.connector_names[CONNECTOR_ID] = "Salesforce"

    def now(self) -> int:
        return get_epoch_timestamp_in_ms() + self.hours * HOUR_MS

    async def _parsed(self, _event: object) -> AsyncIterator[object]:
        for event in (IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE):
            yield PipelineEvent(event=event, data=PipelineEventData(record_id="r"))

    async def stream(self, request: web.Request) -> web.Response:
        """What the connectors service's route answers."""
        record = await self.world.trash.provider.graph_provider.get_record_by_id(request.match_info["key"])
        try:
            with streaming_for_indexing():
                response = await self.world.connector.stream_record(record)
                return web.Response(body=b"".join([chunk async for chunk in response.body_iterator]))
        except HTTPException as e:
            return web.json_response({"detail": e.detail}, status=e.status_code, headers=e.headers)

    def queued(self, item: str, **fields: object) -> dict[str, Any]:
        key = self.world.trash.row(item)["_key"]
        self.setup.graph.add_queued(key, CONNECTOR_ID, queued_at_ms=self.now() - 60_000, **fields)
        return self.setup.graph.records[key]


@pytest.fixture
async def indexer(world: HttpWorld, serve: Any, monkeypatch: pytest.MonkeyPatch) -> _Indexer:  # noqa: ANN401, F811
    indexer = _Indexer(world, monkeypatch)
    serve.add("/api/v1/internal/stream/record/{key}", indexer.stream)
    endpoint = {"connectors": {"endpoint": await serve.up()}}
    indexer.setup.handler.config_service.get_config = AsyncMock(return_value=endpoint)
    return indexer


class TestInTheIndexer:
    @ITEMS
    @EACH
    async def test_it_waits_in_line_with_the_reason_and_is_indexed_when_that_is_over(
        self, world: HttpWorld, indexer: _Indexer, cause: str, item: str,
    ) -> None:
        happens, _, words = CAUSES[cause]
        record = indexer.queued(item)
        happens(world)

        await _run(indexer.setup, record["_key"])

        assert record["indexingStatus"] == QUEUED
        limited = cause in TOO_MUCH and "Salesforce is limiting how often PipesHub can read from it" in record["reason"]
        assert limited or words in record["reason"]
        assert indexer.now() < record["retryNotBefore"] <= indexer.now() + HOUR_MS
        _put_right(world)
        indexer.hours = 2
        assert await _run(indexer.setup, record["_key"]) == ["parsing_complete", "indexing_complete"]
        assert "retryNotBefore" not in record

    @EACH
    async def test_after_a_day_it_fails_and_a_sync_that_works_again_brings_it_back(
        self, world: HttpWorld, indexer: _Indexer, cause: str,
    ) -> None:
        happens, _, _ = CAUSES[cause]
        record = indexer.queued(DEAL, rateLimitedSince=indexer.now() - 24 * HOUR_MS + 1000, retryNotBefore=indexer.now() - 1000)
        happens(world)
        with contextlib.suppress(HTTPException):
            await world.sync()

        await _run(indexer.setup, record["_key"])

        assert record["indexingStatus"] == FAILED
        _fail(world, DEAL, record["reason"])
        _put_right(world)
        await world.sync()
        assert world.trash.row(DEAL)["indexingStatus"] == QUEUED


def _fail(world: HttpWorld, item: str, reason: str) -> None:
    """As every graph store writes it: with the time. Very old versions did not."""
    failed_at = get_epoch_timestamp_in_ms() + world.org.days * 24 * HOUR_MS
    world.trash.row(item).update(indexingStatus=FAILED, reason=reason, failedAt=failed_at)


def _failed(world: HttpWorld, *items: str) -> set[str]:
    """Those of ``items`` (none: of the deals) that are not in line again."""
    return {item for item in items or DEALS if world.trash.row(item)["indexingStatus"] == FAILED}


def _before_this_version(world: HttpWorld) -> None:
    """What was synced and indexed until now was so by a version that noted nothing of the connected account."""
    points = world.trash.graph.sync_points
    for key in [key for key in points if key.endswith("/connected_account")]:
        del points[key]


def _text(refusal: HTTPException) -> str:
    return str(refusal.detail)


def _raised(call: Callable[[], object]) -> str:
    with pytest.raises(HTTPException) as raised:
        call()
    return _text(raised.value)


# The reasons that earlier versions stored for what was not the record's fault, in their own words.
ALWAYS_PASSED = {
    "daily limit": rate_limited_gave_up("Salesforce", 0, 0, 24),
    "sign-in": _text(map_source_status(401, connector="Salesforce")),
    "not connected": _text(connector_not_ready("Salesforce")),
    "switched off": _raised(lambda: refuse_connector_state({"name": "Salesforce", "type": "Salesforce", "isActive": False})),
}
OUTAGES = {
    "could not be reached": for_synced_item(SOURCE_UNAVAILABLE, "FILE", "Salesforce"),
    "502": _text(map_source_status(503, connector="Salesforce")),
    "504": _text(map_source_status(504, connector="Salesforce")),
    "too many requests": _text(map_source_status(429, connector="Salesforce")),
}
RIGHTS = {
    "kind refused": _text(map_source_status(400, connector="Salesforce")),
    "403": _text(map_source_status(403, connector="Salesforce")),
    "404": _text(map_source_status(404, connector="Salesforce")),
}


class TestFailedRecordsComeBack:
    @ITEMS
    @pytest.mark.parametrize("dated", [True, False], ids=["", "no time stored"])
    @pytest.mark.parametrize("reason", [*ALWAYS_PASSED.values(), *OUTAGES.values(), *RIGHTS.values()],
                             ids=[*ALWAYS_PASSED, *OUTAGES, *RIGHTS])
    async def test_what_an_earlier_version_left_behind_with_the_first_normal_sync(
        self, world: HttpWorld, reason: str, item: str, dated: bool,
    ) -> None:
        _before_this_version(world)
        _fail(world, item, reason)
        if not dated:
            del world.trash.row(item)["failedAt"]

        await world.sync()

        assert world.trash.row(item)["indexingStatus"] == QUEUED
        _fail(world, item, reason)
        await world.sync()
        again = world.trash.row(item)["indexingStatus"]
        assert again == (QUEUED if reason in ALWAYS_PASSED.values() else FAILED), "once; then it is the record's own"

    @pytest.mark.parametrize("fault", [
        lambda: httpx.ConnectError("gone"), lambda: refused(403, "API_DISABLED_FOR_ORG"),
    ], ids=["no line", "no API"])
    @pytest.mark.parametrize("reason", [*OUTAGES.values(), RIGHTS["403"]], ids=[*OUTAGES, "403"])
    async def test_after_a_sync_that_an_outage_ended(
        self, world: HttpWorld, reason: str, fault: Callable[[], httpx.Response | Exception],
    ) -> None:
        """An account that may not use the API for a while got the same answer as for one file, before this version."""
        world.org.trouble = lambda _n, _asked: fault()
        with pytest.raises(HTTPException):
            await world.sync()
        _fail(world, DEAL, reason)
        world.org.trouble = lambda _n, _asked: None

        await world.sync()

        assert world.trash.row(DEAL)["indexingStatus"] == QUEUED

    async def test_after_an_outage_that_no_sync_met(self, world: HttpWorld) -> None:
        """Where somebody starts each sync by hand, a record can wait its whole day between two of them."""
        account = next(point for key, point in world.trash.graph.sync_points.items() if key.endswith("/connected_account"))
        _fail(world, DEAL, OUTAGES["502"])
        account["beganAt"] -= 24 * HOUR_MS
        await world.sync()
        assert world.trash.row(DEAL)["indexingStatus"] == FAILED, "a sync each day would have met it"
        account["beganAt"] -= 72 * HOUR_MS

        await world.sync()

        assert world.trash.row(DEAL)["indexingStatus"] == QUEUED

    async def test_of_a_kind_the_account_may_read_again(self, world: HttpWorld) -> None:
        _deals_may_not_be_read(world)
        await world.sync()
        reason = "The Salesforce account PipesHub is signed in with may not read this kind of item"
        for item in (DEAL, CASE):
            _fail(world, item, reason)
        await world.sync()
        assert world.trash.row(DEAL)["indexingStatus"] == FAILED, "not before it may"

        _put_right(world)
        await world.sync()

        assert world.trash.row(DEAL)["indexingStatus"] == QUEUED
        assert world.trash.row(CASE)["indexingStatus"] == FAILED, "nothing changed for the cases"

    async def test_of_an_account_that_sees_only_some_deals(self, world: HttpWorld) -> None:
        """What passed by itself is over for them too. The right they lack is not."""
        world.org.rights[ADMIN] = VIEW_ALL_ON_EACH - {"Opportunity"}
        world.org.sees[ADMIN] = {DEAL, DEALS[1]}
        await world.sync()
        _fail(world, DEAL, ALWAYS_PASSED["daily limit"])
        _fail(world, DEALS[1], RIGHTS["403"])

        await world.sync()
        assert [world.trash.row(deal)["indexingStatus"] for deal in DEALS[:2]] == [QUEUED, FAILED]

        world.org.rights[ADMIN] = VIEW_ALL_ON_EACH
        await world.sync()
        assert world.trash.row(DEALS[1])["indexingStatus"] == QUEUED

    async def test_what_an_earlier_version_left_comes_in_portions_and_each_record_once(
        self, world: HttpWorld, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Each costs Salesforce a few requests, and there can be very many."""
        monkeypatch.setattr(record_waits, "AT_ONCE", 5)
        _before_this_version(world)
        for changed, deal in enumerate(DEALS):
            _fail(world, deal, RIGHTS["404"])
            world.trash.row(deal)["sourceLastModifiedTimestamp"] = changed
        lately = (CASE, TASK)

        await world.sync()
        assert _failed(world) == {*DEALS[:7]}, "what changed last comes first"
        for item in (DEALS[11], *lately):
            _fail(world, item, RIGHTS["404"] if item == DEALS[11] else ALWAYS_PASSED["daily limit"])

        await world.sync()
        assert _failed(world, *DEALS, *lately) == {*DEALS[:4], DEALS[11]}, "what fails now need not wait for the old ones"
        for item in lately:
            _fail(world, item, RIGHTS["404"])

        await world.sync()
        assert _failed(world, *DEALS, *lately) == {DEALS[11], *lately}, "once is enough"
        await world.sync()
        assert _failed(world, *DEALS, *lately) == {DEALS[11], *lately}

    async def test_one_that_fails_each_time_holds_up_no_other(
        self, world: HttpWorld, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(record_waits, "AT_ONCE", 1)
        await world.sync()
        for later, deal in enumerate(DEALS[:2]):
            _fail(world, deal, ALWAYS_PASSED["daily limit"])
            world.trash.row(deal)["failedAt"] += later
        await world.sync()
        assert _failed(world) == {DEALS[1]}
        _fail(world, DEALS[0], ALWAYS_PASSED["daily limit"])

        await world.sync()

        assert _failed(world) == {DEALS[0]}

    async def test_not_by_a_sync_that_did_not_work_either(self, world: HttpWorld) -> None:
        _fail(world, DEAL, ALWAYS_PASSED["daily limit"])
        world.org.trouble = lambda _n, _asked: day_spent()

        with pytest.raises(HTTPException):
            await world.sync()

        assert world.trash.row(DEAL)["indexingStatus"] == FAILED

    async def test_a_sync_reads_the_records_themselves_no_more_for_it(self, world: HttpWorld) -> None:
        await world.sync()
        quiet = len(world.org.asked)
        _fail(world, DEAL, ALWAYS_PASSED["sign-in"])

        await world.sync()

        assert world.trash.row(DEAL)["indexingStatus"] == QUEUED
        assert len(world.org.asked) == quiet
