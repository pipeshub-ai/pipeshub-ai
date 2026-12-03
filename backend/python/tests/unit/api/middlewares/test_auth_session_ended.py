"""A session token is refused at once by the Python services when anything has ended its session since it began, whatever
Node's cached answer says, and whatever happened after the ending.

Node records the latest time an account's session ended (sign-out, password change, role change, lock, deletion, its
membership ending) and, for a removed organisation, the whole organisation's. A session began at the token's `sst`; it
has ended when that time is at or after it. There is no allowance for any event. Real signed tokens; Node's caller-role
lookup is faked and answers "valid" throughout, as a cached answer would.
"""

import asyncio
import logging
import time
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import jwt
import pytest
from starlette.requests import Request

from app.api.middlewares import auth as auth_module
from app.api.middlewares.auth import SESSION_ENDED_PREFIX, AuthRejected, authMiddleware
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from tests.support.settle import settle

JWT_SECRET = "session-secret-for-sign-out-tests"
SCOPED_SECRET = "scoped-secret-for-sign-out-tests"
KEYS = {"jwtSecret": JWT_SECRET, "scopedJwtSecret": SCOPED_SECRET}
USER_KEY = f"{SESSION_ENDED_PREFIX}o1/u1"
ORG_KEY = f"{SESSION_ENDED_PREFIX}o1/_org"
ENDING_TYPES = ["LOGOUT", "PASSWORD CHANGED", "ROLE CHANGED", "ACCOUNT BLOCKED", "ACCOUNT DELETED", "ACCOUNT RESTORED",
                "ACCOUNT DISABLED", "MEMBERSHIP ENDED"]


class _Store:
    """The key-value store: the secrets, and whatever session ends a test records."""

    def __init__(self, ended: dict[str, object] | None = None, fail: bool = False, hang: bool = False) -> None:
        self.ended = ended or {}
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
    assert store.reads == [USER_KEY, ORG_KEY]


async def test_every_request_reads_the_store() -> None:
    store = _Store()
    token = _token()
    for _ in range(3):
        await authMiddleware(_request(token, store))
    assert store.reads == [USER_KEY, ORG_KEY] * 3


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
