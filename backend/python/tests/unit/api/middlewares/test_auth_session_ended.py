"""A session token is refused at once by the Python services when anything has ended its session since it began, whatever
Node's cached answer says, and whatever happened after the ending.

Node records the latest time an account's session ended (sign-out, password change, role change, lock, deletion, its
membership ending) and, for a removed organisation, the whole organisation's. A session began at the token's `sst`; it
has ended when that time is at or after it. There is no allowance for any event. Real signed tokens; Node's caller-role
lookup is faked and answers "valid" throughout, as a cached answer would.
"""

import asyncio
import json
import logging
import time
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import jwt
import pytest
from starlette.requests import Request

from app.api.middlewares import auth as auth_module
from app.api.middlewares.auth import (
    REPLAY_STATE_KEY,
    SESSION_ENDED_PREFIX,
    AuthRejected,
    authMiddleware,
)
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from tests.support.settle import settle

JWT_SECRET = "session-secret-for-sign-out-tests"
SCOPED_SECRET = "scoped-secret-for-sign-out-tests"
KEYS = {"jwtSecret": JWT_SECRET, "scopedJwtSecret": SCOPED_SECRET}
USER_KEY = f"{SESSION_ENDED_PREFIX}o1/u1"
ORG_KEY = f"{SESSION_ENDED_PREFIX}o1/_org"
REPLAY_DONE = {"state": "done", "at": 1, "instance": "node-1"}
REPLAY_RUNNING = {"state": "running", "at": 2, "instance": "node-1"}
ENDING_TYPES = ["LOGOUT", "PASSWORD CHANGED", "ROLE CHANGED", "ACCOUNT BLOCKED", "ACCOUNT DELETED", "ACCOUNT RESTORED",
                "ACCOUNT DISABLED", "MEMBERSHIP ENDED"]


class _Store:
    """The key-value store: the secrets, and whatever session ends a test records."""

    def __init__(self, ended: dict[str, object] | None = None, fail: bool = False, hang: bool = False) -> None:
        # Node's record that its session-end records are complete: a cached Node answer is used only then.
        self.ended: dict[str, object] = {REPLAY_STATE_KEY: REPLAY_DONE, **(ended or {})}
        self.fail = fail
        self.hang = hang
        self.reads: list[str] = []

    async def get_config(self, key: str, **kwargs: object) -> object:
        if key.startswith(SESSION_ENDED_PREFIX):
            self.reads.append(key)
            assert kwargs.get("use_cache") is False, "a session end must never come from a cache"
            if self.hang:
                await asyncio.sleep(30)
            if self.fail:
                raise ConnectionError("store down")
            return self.ended.get(key)
        return KEYS


def _record(at: int, kind: str = "LOGOUT") -> dict[str, object]:
    return {"at": at, "type": kind}


def _token(sst: int | None = None, **claims: object) -> str:
    now_ms = int(time.time() * 1000)
    start = now_ms if sst is None else sst
    payload = {"userId": "u1", "orgId": "o1", "role": "member", "iat": now_ms // 1000, "sst": start,
               "exp": now_ms // 1000 + 600, **claims}
    return jwt.encode(payload, JWT_SECRET, "HS256")


def _request(token: str, store: _Store) -> Request:
    app = SimpleNamespace(container=SimpleNamespace(logger=lambda: logging.getLogger("sign-out"), config_service=lambda: store))
    return Request({"type": "http", "method": "GET", "path": "/api/v1/x", "query_string": b"", "app": app,
                    "headers": [(b"authorization", f"Bearer {token}".encode())]})


@pytest.fixture(autouse=True)
def _node() -> Iterator[AsyncMock]:
    auth_module._session_checks.clear()
    with patch("app.api.middlewares.auth.fetch_caller_role", new_callable=AsyncMock,
               return_value=CallerRole(CallerRoleStatus.VALID, "member")) as lookup:
        yield lookup
    auth_module._session_checks.clear()


async def _refused(token: str, store: _Store) -> AuthRejected:
    with pytest.raises(AuthRejected) as caught:
        await authMiddleware(_request(token, store))
    return caught.value


async def test_a_session_nothing_has_ended_is_accepted() -> None:
    request = await authMiddleware(_request(_token(), _Store()))
    assert request.state.user["userId"] == "u1"


@pytest.mark.parametrize("kind", ENDING_TYPES)
async def test_any_ending_after_the_session_began_refuses_it_while_node_answer_is_cached(kind: str, _node: AsyncMock) -> None:
    now = int(time.time() * 1000)
    token = _token(sst=now - 5_000)
    store = _Store()
    await authMiddleware(_request(token, store))  # Node says valid; the answer is now cached
    store.ended[USER_KEY] = _record(now, kind)
    refused = await _refused(token, store)
    assert (refused.status_code, refused.reason) == (401, "session_ended")
    assert _node.await_count == 1, "the refusal came from the store, not from a new question to Node"


@pytest.mark.parametrize("kind", ENDING_TYPES)
async def test_an_ending_before_the_session_began_leaves_it_alone(kind: str) -> None:
    now = int(time.time() * 1000)
    await authMiddleware(_request(_token(sst=now), _Store({USER_KEY: _record(now - 1, kind)})))


@pytest.mark.parametrize("kind", ENDING_TYPES)
async def test_there_is_no_allowance_an_ending_a_moment_after_the_session_began_refuses_it(kind: str) -> None:
    sst = int(time.time() * 1000) - 100
    assert (await _refused(_token(sst=sst), _Store({USER_KEY: _record(sst + 1, kind)}))).reason == "session_ended"


async def test_an_ending_at_the_very_millisecond_the_session_began_refuses_it() -> None:
    sst = int(time.time() * 1000) - 100
    assert (await _refused(_token(sst=sst), _Store({USER_KEY: _record(sst)}))).reason == "session_ended"


async def test_a_session_that_began_after_every_ending_is_not_undone_by_them() -> None:
    now = int(time.time() * 1000)
    store = _Store({USER_KEY: _record(now - 10, "ROLE CHANGED")})
    await authMiddleware(_request(_token(sst=now), store))


async def test_a_demoted_admins_token_is_refused_whenever_it_was_issued_before_the_demotion() -> None:
    """Python authorises admin routes from the token's own role claim, so the demotion must end the session, with no allowance."""
    now = int(time.time() * 1000)
    admin_token = _token(sst=now - 300, role="admin")
    store = _Store()
    request = await authMiddleware(_request(admin_token, store))
    assert request.state.user["role"] == "admin"
    store.ended[USER_KEY] = _record(now, "ROLE CHANGED")
    assert (await _refused(admin_token, store)).reason == "session_ended"


async def test_a_removed_organisation_ends_every_session_in_it_and_no_other() -> None:
    now = int(time.time() * 1000)
    token = _token(sst=now - 5_000)
    assert (await _refused(token, _Store({ORG_KEY: _record(now, "ORG REMOVED")}))).reason == "session_ended"
    other_org = f"{SESSION_ENDED_PREFIX}o2/_org"
    await authMiddleware(_request(token, _Store({other_org: _record(now, "ORG REMOVED")})))


# A record can appear after Node's answer for a token is cached, for instance written again from the stored rows when Node starts.
# It is read on every request, so it counts at once; one older than the session's start never does.
@pytest.mark.parametrize("key,kind", [(USER_KEY, "LOGOUT"), (USER_KEY, "MEMBERSHIP ENDED"), (ORG_KEY, "ORG REMOVED")])
async def test_a_record_that_appears_after_the_answer_is_cached_refuses_the_next_request_at_once(
    key: str, kind: str, _node: AsyncMock
) -> None:
    now = int(time.time() * 1000)
    token = _token(sst=now - 5_000)
    store = _Store()
    await authMiddleware(_request(token, store))
    await authMiddleware(_request(token, store))
    assert _node.await_count == 1, "the second request used the cached answer"
    store.ended[key] = _record(now - 1_000, kind)  # after the session began, written later
    assert (await _refused(token, store)).reason == "session_ended"
    assert _node.await_count == 1, "refused from the store without waiting for the cached answer to run out"


@pytest.mark.parametrize("key,kind", [(USER_KEY, "LOGOUT"), (USER_KEY, "MEMBERSHIP ENDED"), (ORG_KEY, "ORG REMOVED")])
async def test_a_record_older_than_the_session_start_that_appears_after_the_answer_is_cached_changes_nothing(
    key: str, kind: str, _node: AsyncMock
) -> None:
    now = int(time.time() * 1000)
    token = _token(sst=now - 5_000)
    store = _Store()
    await authMiddleware(_request(token, store))
    store.ended[key] = _record(now - 5_001, kind)  # a millisecond before the session began
    await authMiddleware(_request(token, store))
    assert _node.await_count == 1


# Node's remembered answer is used only while Node has recorded that its session-end records are complete (`_replay` is `done`):
# after a restart some records may not be written yet, and until then Node is asked each time.
async def test_while_the_records_are_not_complete_node_is_asked_and_its_refusal_wins(_node: AsyncMock) -> None:
    now = int(time.time() * 1000)
    token = _token(sst=now - 5_000)
    store = _Store()
    await authMiddleware(_request(token, store))  # the answer is cached
    store.ended[REPLAY_STATE_KEY] = REPLAY_RUNNING
    _node.return_value = CallerRole(CallerRoleStatus.REJECTED)
    refused = await _refused(token, store)
    assert (refused.status_code, refused.reason) == (401, "session_ended")
    assert _node.await_count == 2, "the cached answer was not used"


@pytest.mark.parametrize("state", [None, REPLAY_RUNNING, "", "soon", "{not json", True, [], {"state": "done"},
                                   {"state": "finished", "at": 1}, {"state": "done", "at": "soon"}, {"at": 1},
                                   {"state": "done", "at": "1"}, {"state": "done", "at": True},
                                   {"state": "done", "at": 10**400}, '{"state": "done", "at": 1e400}'],
                         ids=["missing", "running", "empty", "text", "unparsable", "bool", "list", "no-time", "other-state",
                              "bad-time", "no-state", "time-as-text", "time-as-bool", "time-too-large", "time-infinite"])
async def test_a_state_other_than_done_means_node_is_asked_each_time(state: object, _node: AsyncMock) -> None:
    store = _Store({REPLAY_STATE_KEY: state})
    token = _token()
    for _ in range(3):
        await authMiddleware(_request(token, store))
    assert _node.await_count == 3


@pytest.mark.parametrize("state", [REPLAY_DONE, json.dumps(REPLAY_DONE)], ids=["record", "json text"])
async def test_a_done_state_lets_the_cached_answer_be_used(state: object, _node: AsyncMock) -> None:
    store = _Store({REPLAY_STATE_KEY: state})
    token = _token()
    for _ in range(3):
        await authMiddleware(_request(token, store))
    assert _node.await_count == 1


async def test_an_answer_fetched_while_the_records_are_not_complete_is_kept_for_when_they_are(_node: AsyncMock) -> None:
    store = _Store({REPLAY_STATE_KEY: REPLAY_RUNNING})
    token = _token()
    await authMiddleware(_request(token, store))
    assert _node.await_count == 1
    store.ended[REPLAY_STATE_KEY] = REPLAY_DONE
    await authMiddleware(_request(token, store))
    assert _node.await_count == 1


async def test_a_failed_read_of_the_session_end_store_drops_the_cached_answers(_node: AsyncMock) -> None:
    token = _token()
    store = _Store()
    await authMiddleware(_request(token, store))
    other = _token(userId="u2")
    await authMiddleware(_request(other, store))
    assert _node.await_count == 2
    store.fail = True
    assert (await _refused(token, store)).reason == "unconfirmed"
    assert _node.await_count == 2, "the failed read was answered without asking Node"
    store.fail = False
    await authMiddleware(_request(token, store))
    await authMiddleware(_request(other, store))
    assert _node.await_count == 4, "both tokens were asked about again"


async def test_a_state_that_cannot_be_read_answers_503_at_once_without_asking_node(_node: AsyncMock) -> None:
    store = _Store(fail=True)
    refused = await _refused(_token(), store)
    assert (refused.status_code, refused.reason, refused.headers) == (503, "unconfirmed", {"Retry-After": "5"})
    assert store.reads == [REPLAY_STATE_KEY], "no record was read after the state failed"
    assert _node.await_count == 0


async def test_a_state_read_that_fails_leaves_lookups_in_flight_alone(_node: AsyncMock) -> None:
    release = asyncio.Event()
    started = asyncio.Event()

    async def slow(*_args: object, **_kwargs: object) -> CallerRole:
        started.set()
        await release.wait()
        return CallerRole(CallerRoleStatus.VALID, "member")

    _node.side_effect = slow
    token = _token()
    first = asyncio.ensure_future(authMiddleware(_request(token, _Store())))
    await started.wait()
    assert (await _refused(_token(userId="u2"), _Store(fail=True))).reason == "unconfirmed"
    joined = asyncio.Event()
    real_shield = asyncio.shield
    waits = 0

    def shield(task: asyncio.Future[CallerRole]) -> asyncio.Future[CallerRole]:
        nonlocal waits
        waits += 1
        if waits == 1:  # the first request began its wait before the patch; the second request reaches the wait on the lookup in flight
            joined.set()
        return real_shield(task)

    with patch("app.api.middlewares.caller_role.asyncio.shield", side_effect=shield):
        second = asyncio.ensure_future(authMiddleware(_request(token, _Store())))
        try:
            await asyncio.wait_for(joined.wait(), 5)
            assert not second.done()
        finally:
            release.set()
    await asyncio.gather(first, second)
    assert _node.await_count == 1, "the second request joined the lookup that was in flight"


async def test_a_token_that_does_not_say_when_its_session_began_is_refused() -> None:
    now = int(time.time())
    legacy = jwt.encode({"userId": "u1", "orgId": "o1", "role": "member", "iat": now, "exp": now + 600}, JWT_SECRET, "HS256")
    refused = await _refused(legacy, _Store())
    assert (refused.status_code, refused.reason) == (401, "no_session_start")


async def test_a_bare_number_from_before_records_still_reads_as_a_time() -> None:
    now = int(time.time() * 1000)
    assert (await _refused(_token(sst=now - 1_000), _Store({USER_KEY: now}))).reason == "session_ended"


@pytest.mark.parametrize("recorded", [None, "", "soon", {"jwtSecret": "x"}, {"type": "LOGOUT"}, {"at": "soon"}, True, []])
async def test_a_value_that_is_not_a_time_is_no_ending(recorded: object) -> None:
    await authMiddleware(_request(_token(), _Store({USER_KEY: recorded})))


async def test_the_refusal_forgets_the_cached_answer_for_that_token(_node: AsyncMock) -> None:
    now = int(time.time() * 1000)
    token = _token(sst=now - 5_000)
    store = _Store({USER_KEY: _record(now)})
    await _refused(token, store)
    store.ended.clear()
    await authMiddleware(_request(token, store))
    assert _node.await_count == 2


async def test_another_user_or_org_ending_does_not_affect_this_token() -> None:
    now = int(time.time() * 1000) + 10
    store = _Store({f"{SESSION_ENDED_PREFIX}o1/u2": _record(now), f"{SESSION_ENDED_PREFIX}o2/u1": _record(now)})
    await authMiddleware(_request(_token(), store))
    assert store.reads == [REPLAY_STATE_KEY, USER_KEY, ORG_KEY]


async def test_every_request_reads_the_store() -> None:
    store = _Store()
    token = _token()
    for _ in range(3):
        await authMiddleware(_request(token, store))
    assert store.reads == [REPLAY_STATE_KEY, USER_KEY, ORG_KEY] * 3


async def test_an_unreadable_store_is_not_read_as_nothing_having_ended_and_answers_with_retry_after() -> None:
    refused = await _refused(_token(), _Store(fail=True))
    assert (refused.status_code, refused.reason) == (503, "unconfirmed")
    assert refused.headers == {"Retry-After": "5"}


async def test_a_store_that_does_not_answer_is_given_up_on_quickly() -> None:
    with patch.object(auth_module, "SESSION_ENDED_READ_TIMEOUT_SECONDS", 0.05):
        refused = await settle(_refused(_token(), _Store(hang=True)))
    assert (refused.status_code, refused.reason) == (503, "unconfirmed")
    assert refused.headers == {"Retry-After": "5"}


def test_the_session_end_is_stored_as_plain_text_because_node_writes_it_that_way() -> None:
    from app.config.providers import encrypted_store
    from app.config.providers.etcd import etcd3_encrypted_store

    for key in (USER_KEY, ORG_KEY):
        assert encrypted_store.is_unencrypted_key(key)
        assert etcd3_encrypted_store.is_unencrypted_key(key)
    assert not encrypted_store.is_unencrypted_key("/services/smtp")
