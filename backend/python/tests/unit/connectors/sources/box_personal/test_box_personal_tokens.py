"""Box Personal's sign-in: a refused or expired token is renewed once, through the platform, and a refresh token
Box no longer accepts ends the run with a "sign in to Box again" failure."""

from __future__ import annotations

import asyncio
import logging

import pytest
from box_personal_fakes import CONFIG_PATH, LOGIN, World

from app.connectors.core.base.connector.failure_notices import (
    ReconnectRequiredError,
    RenewalUnavailableError,
)
from app.connectors.sources.box_personal.tokens import NOT_SIGNED_IN, SIGN_IN_AGAIN
from tests.support.eventually import until
from tests.support.log_capture import assert_not_logged
from tests.support.settle import settle


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World(monkeypatch)


async def _stored_token(world: World) -> str:
    return (await world.config.get_config(CONFIG_PATH))["credentials"]["access_token"]


async def test_a_401_renews_the_token_once_and_repeats_the_call(world: World, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    await world.sign_in()
    world.box.add("f1", "file", "a.pdf")
    world.box.accepted_tokens = set()  # Box stopped accepting access-1 (it expired early)

    await world.sync()

    assert world.refresher.calls == ["refresh-1"]
    assert world.box.token == "access-2"
    assert await _stored_token(world) == "access-2"
    assert "f1" in world.store.records
    me_calls = world.box.called("users_get_user_me")
    # Refused once, sent again with the new token, and asked once more before anything else is read with that token.
    assert len(me_calls) == 3
    assert_not_logged(caplog.records, "access-1", "access-2", "refresh-1", "refresh-2", LOGIN)


async def test_two_calls_refused_together_share_one_refresh(world: World) -> None:
    await world.sign_in()
    world.box.accepted_tokens = set()
    world.refresher.gate = asyncio.Event()

    first = asyncio.ensure_future(world.connector._call("users_get_user_me"))
    second = asyncio.ensure_future(world.connector._call("users_get_user_me"))
    # Both were refused and are waiting on the one refresh in flight.
    await until(lambda: len(world.box.called("users_get_user_me")) == 2 and len(world.refresher.calls) == 1)
    world.refresher.gate.set()
    answers = await settle(asyncio.gather(first, second))

    assert [a.success for a in answers] == [True, True]
    assert world.refresher.calls == ["refresh-1"]
    assert world.box.token == "access-2"


async def test_a_revoked_refresh_token_asks_the_user_to_sign_in_again(world: World) -> None:
    await world.sign_in()
    world.box.accepted_tokens = set()
    world.refresher.revoked = True

    with pytest.raises(ReconnectRequiredError) as raised:
        await world.sync()

    assert str(raised.value) == SIGN_IN_AGAIN
    assert world.refresher.calls == ["refresh-1"]
    world.notices.assert_awaited_once()
    assert world.notices.await_args.args[1] == SIGN_IN_AGAIN
    assert world.store.records == {}


async def test_a_token_box_refuses_right_after_its_renewal_is_a_sign_in_failure(world: World) -> None:
    """A second 401 is Box's answer about the account, not an expired token: no second refresh."""
    await world.sign_in()
    world.box.accepted_tokens = set()
    refresh = world.refresher.refresh_now

    async def renewed_but_refused(*args: object) -> object:
        token = await refresh(*args)
        world.box.accepted_tokens = set()
        return token

    world.refresher.refresh_now = renewed_but_refused

    with pytest.raises(ReconnectRequiredError, match="Sign in to Box again"):
        await world.connector._call("users_get_user_me")

    assert world.refresher.calls == ["refresh-1"]


async def test_an_expired_stored_token_is_renewed_before_the_first_call(world: World) -> None:
    await world.sign_in(expired=True)

    await world.sync()

    assert world.refresher.calls == ["refresh-1"]
    # Nothing was sent with the expired token.
    assert len(world.box.called("users_get_user_me")) == 1
    assert world.box.token == "access-2"


async def test_a_token_another_process_already_renewed_is_adopted_without_a_refresh(world: World) -> None:
    await world.sign_in()
    # Another process renewed while this one still held access-1.
    config = await world.config.get_config(CONFIG_PATH)
    config["credentials"] = {**config["credentials"], "access_token": "access-9", "refresh_token": "refresh-9"}
    await world.config.set_config(CONFIG_PATH, config)
    world.box.accepted_tokens = {"access-9"}

    answer = await world.connector._call("users_get_user_me")

    assert answer.success
    assert world.refresher.calls == []
    assert world.box.token == "access-9"


async def test_no_refresh_token_is_a_sign_in_failure(world: World) -> None:
    await world.sign_in(refresh=None)
    world.box.accepted_tokens = set()

    with pytest.raises(ReconnectRequiredError, match="Sign in to Box again"):
        await world.connector._call("users_get_user_me")

    assert world.refresher.calls == []


async def test_no_stored_sign_in_is_a_sign_in_failure(world: World) -> None:
    await world.config.set_config(CONFIG_PATH, {"auth": {"oauthConfigId": "app-1"}})

    with pytest.raises(ReconnectRequiredError) as raised:
        await world.sync()

    assert str(raised.value) == NOT_SIGNED_IN
    assert world.box.calls == []


async def test_a_refresh_that_fails_for_a_passing_reason_is_not_a_sign_in_failure(world: World) -> None:
    await world.sign_in()
    world.box.accepted_tokens = set()

    async def unreachable(*_: object) -> object:
        raise ConnectionError("token endpoint https://api.box.com/oauth2/token unreachable for client cid")

    world.refresher.refresh_now = unreachable

    with pytest.raises(RenewalUnavailableError) as raised:
        await world.connector._call("users_get_user_me")

    assert not isinstance(raised.value, ReconnectRequiredError)
    assert "api.box.com" not in str(raised.value)


async def test_a_read_begun_before_a_renewal_does_not_put_the_old_token_back(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sync loads its token while a reindex renews it: the older read must not undo the renewal."""
    await world.sign_in()
    tokens, read = world.connector.tokens, world.config.get_config
    started, held, renewal_settled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class SaysWhenItWaits(asyncio.Lock):
        async def acquire(self) -> bool:
            if self.locked():
                renewal_settled.set()
            return await super().acquire()

    tokens._lock = SaysWhenItWaits()

    async def slow_first_read(*args: object, **kwargs: object) -> object:
        monkeypatch.setattr(world.config, "get_config", read)
        value = await read(*args, **kwargs)
        started.set()
        await held.wait()
        return value

    monkeypatch.setattr(world.config, "get_config", slow_first_read)
    load = asyncio.create_task(tokens.load())
    await started.wait()
    renewal = asyncio.create_task(tokens.renew("access-1"))
    renewal.add_done_callback(lambda _: renewal_settled.set())
    await renewal_settled.wait()  # it waits for the read or, were the read not to hold the lock, has finished
    held.set()

    await load
    assert await renewal == "access-2"
    assert world.box.token == tokens.access_token == "access-2"
