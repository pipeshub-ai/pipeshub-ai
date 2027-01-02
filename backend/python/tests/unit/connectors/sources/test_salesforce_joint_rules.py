"""A restriction rule on tasks takes the logged calls out of the texts of deals and cases, whichever part of a sync finds it."""
import pytest
from fastapi import HTTPException

from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.sources.client.salesforce.salesforce import SalesforceResponse
from tests.unit.connectors.sources.test_salesforce_discussions import (
    CALL,
    QUIET_CASE,
    QUIET_DEAL,
)
from tests.unit.connectors.sources.test_salesforce_field_security import BO, CASE
from tests.unit.connectors.sources.test_salesforce_hidden_values import _Indexed, world  # noqa: F401
from tests.unit.connectors.sources.test_salesforce_restored_items import DEAL, TASK
from tests.unit.ee.permission_sync.test_salesforce_access_follows_source import _rule

CALL_SAYS = ("Call with Bo", "He is cross", "No wonder")
ALL = sorted([DEAL, QUIET_DEAL, CASE, QUIET_CASE])


@pytest.fixture(params=["by query", "by Chatter"])
async def called(request, world: _Indexed) -> _Indexed:  # noqa: F811
    """A logged call with an answer on a deal and on a case. Nobody is kept from a task yet."""
    world.org.lists_posts = request.param == "by query"
    for number, record in enumerate((DEAL, CASE)):
        call = f"{CALL[:14]}{5 + number}AAA"
        world.org.add("Task", call, Subject="Call with Bo", Description="He is cross", Status="Completed", TaskSubtype="Call",
                      WhatId=record, What={"Type": "Opportunity" if record == DEAL else "Case"})
        world.org.reply(world.org.post(call, kind="CallLogPost"), "No wonder")
    await world.connect(BO, "Standard")

    async def access_step(*, api_version: str) -> None:
        """What the real one asks of the rules, for one person and one task: before it works out who sees what, and after."""
        earlier = await world.connector._task_access(api_version, [BO], [TASK])
        await world.connector._task_access(api_version, [BO], [TASK], earlier, last=True)

    world.connector._sync_permissions_edges.side_effect = access_step
    await world.sync_and_index()
    for record in (DEAL, CASE):
        assert not [words for words in CALL_SAYS if words not in world.found(record)]
    world.settle()
    return world


def _gone(called: _Indexed) -> None:
    assert (called.found(DEAL), called.found(CASE)) == ("", ""), "the old texts are out of search"


async def _made_again(called: _Indexed) -> None:
    await called.index()
    for record in (DEAL, CASE):
        assert called.found(record), "its new text is found"
        assert not [words for words in CALL_SAYS if words in called.found(record)]


def _told(called: _Indexed) -> int:
    messages = [call.args[0].message for call in called.connector._notify.await_args_list]
    return len([m for m in messages if "Search does not find them until that is done" in m])


async def test_the_old_texts_go_though_no_new_one_can_be_made(called: _Indexed) -> None:
    called.org.rules = [_rule()]
    await called.sync()
    used_up = (503, "REQUEST_LIMIT_EXCEEDED")
    called.org.feed_answer, called.org.refused = used_up, {"FeedItem": used_up} if called.org.lists_posts else {}
    await called.index()
    _gone(called)

    called.org.feed_answer, called.org.refused = None, {}
    await _made_again(called)


@pytest.mark.parametrize("error", [(403, "REQUEST_LIMIT_EXCEEDED"), (401, "INVALID_SESSION_ID")])
async def test_they_go_where_the_sync_stops_before_the_deals(called: _Indexed, error) -> None:
    called.org.rules = [_rule()]
    called.org.refused = {"Product2": error}
    with pytest.raises(HTTPException):
        await called.connector.run_sync()
    _gone(called)
    assert (called.sent_again(), _told(called)) == (ALL, 1)
    called.org.refused = {}
    await _made_again(called)


def _later(called: _Indexed, how: str) -> None:
    """The sync's first look does not see the rule; whoever asks later does."""
    if how == "switched on meanwhile":
        def switch_on(*_: object) -> None:
            called.org.rules = [_rule()]
    else:
        called.org.rules, right = [_rule()], type(called.org).tooling_query

        async def no_answer(version: str, q: str) -> SalesforceResponse:
            return SalesforceResponse(success=False, error="HTTP 503", status_code=503, message='[{"errorCode": "SERVER_UNAVAILABLE"}]')

        called.org.tooling_query = no_answer

        def switch_on(*_: object) -> None:
            called.org.tooling_query = lambda version, q: right(called.org, version, q)
    called.connector._sync_roles.side_effect = switch_on


@pytest.mark.parametrize("how", ["switched on meanwhile", "could not be read before"])
async def test_they_go_where_only_the_access_step_after_a_stop_finds_the_rule(called: _Indexed, how: str) -> None:
    _later(called, how)
    called.connector._sync_user_groups.side_effect = HTTPException(500, "groups")
    with pytest.raises(HTTPException):
        await called.connector.run_sync()
    _gone(called)
    assert (called.sent_again(), _told(called)) == (ALL, 1)
    await _made_again(called)


@pytest.mark.parametrize("how", ["switched on meanwhile", "could not be read before"])
async def test_they_go_where_that_sync_could_not_read_the_deals(called: _Indexed, how: str) -> None:
    _later(called, how)
    called.org.refused = {"Opportunity": (503, "SERVER_UNAVAILABLE")}
    with pytest.raises(IncompleteSyncError):
        await called.connector.run_sync()
    _gone(called)
    assert (called.sent_again(), _told(called)) == (ALL, 1)
    called.org.refused = {}
    await _made_again(called)


@pytest.mark.parametrize("how", ["switched on meanwhile", "could not be read before"])
async def test_they_go_where_the_access_step_of_a_sync_that_ends_well_finds_the_rule(called: _Indexed, how: str) -> None:
    _later(called, how)
    await called.sync()
    _gone(called)
    assert (called.sent_again(), _told(called)) == (ALL, 1)
    await _made_again(called)
    called.settle()

    await called.sync()
    assert not [words for words in CALL_SAYS if words in called.found(DEAL)], "nor after the next sync"


async def test_a_quiet_sync_asks_for_the_rules_twice_and_takes_nothing_out(called: _Indexed) -> None:
    called.org.asked.clear()
    asked, right = [], called.org.tooling_query

    async def count(version: str, q: str) -> SalesforceResponse:
        asked.append(q)
        return await right(version, q)

    called.org.tooling_query = count
    await called.sync()
    assert (called.trash.written, called.trash.events, len(asked)) == ([], [], 2), "once for the texts, once for the access"
