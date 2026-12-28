"""Tests for app.api.middlewares.caller_role."""

import asyncio
from collections.abc import Callable
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import jwt
import pytest
from starlette.datastructures import Headers

from app.api.middlewares import caller_role
from app.api.middlewares.caller_role import (
    CALLER_ROLE_PATH,
    SERVICE_AUTHORIZATION_HEADER,
    CallerRole,
    CallerRoleCache,
    CallerRoleStatus,
    fetch_caller_role,
    normalize_auth_role,
    repeats_a_credential_header,
)
from app.config.constants.service import (
    DefaultEndpoints,
    TokenScopes,
    config_node_constants,
)

_NODE = "http://nodejs:3000"
_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _config_service(endpoints: dict | None = None) -> AsyncMock:
    config_service = AsyncMock()
    config_service.get_config = AsyncMock(
        return_value={"nodejs": {"endpoint": _NODE}} if endpoints is None else endpoints
    )
    return config_service


def _request(headers: dict) -> MagicMock:
    request = MagicMock()
    request.headers = headers
    return request


def _node(handler):
    """Route the module's outbound httpx client through a MockTransport."""
    return patch(
        "app.api.middlewares.caller_role.httpx.AsyncClient",
        side_effect=lambda **kwargs: _REAL_ASYNC_CLIENT(
            transport=httpx.MockTransport(handler), **kwargs
        ),
    )


_BEARER = {"authorization": "Bearer caller-token"}
_SCOPED_SECRET = "scoped-secret-for-tests"


def _config_with_secret() -> AsyncMock:
    values = {
        config_node_constants.ENDPOINTS.value: {"nodejs": {"endpoint": _NODE}},
        config_node_constants.SECRET_KEYS.value: {"scopedJwtSecret": _SCOPED_SECRET},
    }
    config_service = AsyncMock()
    config_service.get_config = AsyncMock(side_effect=lambda key, **_kwargs: values[key])
    return config_service


def _seen_by_node(seen: list) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"role": "member"})

    return handler


class TestFetchCallerRole:
    @pytest.mark.parametrize("role", ["admin", "member"])
    async def test_returns_nodes_role(self, role):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"role": role})

        with _node(handler):
            result = await fetch_caller_role(_request(_BEARER), _config_service())

        assert result == CallerRole(CallerRoleStatus.VALID, role)
        assert result.is_admin is (role == "admin")
        assert str(seen[0].url) == f"{_NODE}{CALLER_ROLE_PATH}"

    @pytest.mark.parametrize(
        ("body", "kind"),
        [
            ({"role": "member", "kind": "service"}, "service"),
            ({"role": "member", "kind": "person"}, "person"),
            ({"role": "member"}, "person"),
            ({"role": "member", "kind": "Service"}, "person"),
            ({"role": "member", "kind": "admin"}, "person"),
            ({"role": "member", "kind": None}, "person"),
            ({"role": "member", "kind": ["service"]}, "person"),
        ],
    )
    async def test_only_an_exact_service_kind_is_a_service_account(self, body: dict[str, object], kind: str) -> None:
        """An unknown or missing kind is a person: it never widens what the caller may receive."""
        with _node(lambda _: httpx.Response(200, json=body)):
            result = await fetch_caller_role(_request(_BEARER), _config_service())
        assert result.kind == kind
        assert result.is_service_account is (kind == "service")

    async def test_unknown_role_value_is_member(self):
        with _node(lambda _: httpx.Response(200, json={"role": "superadmin"})):
            result = await fetch_caller_role(_request(_BEARER), _config_service())
        assert result == CallerRole(CallerRoleStatus.VALID, "member")

    async def test_401_means_the_token_is_rejected(self):
        """Revoked/expired OAuth or PAT tokens and deleted users come back as 401."""
        with _node(lambda _: httpx.Response(401, json={"message": "revoked"})):
            result = await fetch_caller_role(_request(_BEARER), _config_service())
        assert result.status is CallerRoleStatus.REJECTED
        assert result.is_admin is False

    async def test_403_a_locked_account_is_a_refusal_not_an_unknown(self) -> None:
        """Node answers 403 for a blocked credential. That is a refusal (401 to the caller), not "could not confirm"."""
        with _node(lambda _: httpx.Response(403, json={"message": "blocked"})):
            result = await fetch_caller_role(_request(_BEARER), _config_service())
        assert result.status is CallerRoleStatus.REJECTED
        assert result.is_admin is False

    @pytest.mark.parametrize("status", [400, 404, 500, 503])
    async def test_other_statuses_fail_closed(self, status):
        with _node(lambda _: httpx.Response(status)):
            result = await fetch_caller_role(_request(_BEARER), _config_service())
        assert result == CallerRole(CallerRoleStatus.UNKNOWN)
        assert result.is_admin is False

    async def test_network_error_fails_closed(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        with _node(handler):
            result = await fetch_caller_role(_request(_BEARER), _config_service())
        assert result == CallerRole(CallerRoleStatus.UNKNOWN)

    async def test_an_unreadable_ca_bundle_fails_closed_without_calling_node(self) -> None:
        seen: list = []
        # The context is cached once built; start from none, and leave none behind.
        caller_role._ssl_context.cache_clear()
        with _node(_seen_by_node(seen)), patch(
            "app.api.middlewares.caller_role.httpx.create_ssl_context",
            side_effect=FileNotFoundError("no such CA file"),
        ):
            result = await fetch_caller_role(_request(_BEARER), _config_service())
        caller_role._ssl_context.cache_clear()
        assert result == CallerRole(CallerRoleStatus.UNKNOWN)
        assert seen == []

    async def test_non_json_body_fails_closed(self):
        with _node(lambda _: httpx.Response(200, text="<html>")):
            result = await fetch_caller_role(_request(_BEARER), _config_service())
        assert result == CallerRole(CallerRoleStatus.UNKNOWN)

    async def test_a_personal_access_tokens_current_limit_comes_with_the_role(self) -> None:
        """Node sends a PAT's stored limit, which its owner may have changed since it was issued."""
        limit = {"apps": ["app-1"], "recordGroups": ["rg-1"], "records": []}
        with _node(lambda _: httpx.Response(200, json={"role": "member", "knowledgeLimit": limit})):
            result = await fetch_caller_role(_request(_BEARER), _config_service())
        assert result.status is CallerRoleStatus.VALID
        assert result.knowledge_limit_given is True
        assert result.knowledge_limit == limit

    async def test_a_null_limit_means_everything_the_owner_can_see(self) -> None:
        with _node(lambda _: httpx.Response(200, json={"role": "member", "knowledgeLimit": None})):
            result = await fetch_caller_role(_request(_BEARER), _config_service())
        assert result.knowledge_limit_given is True
        assert result.knowledge_limit is None

    async def test_no_limit_key_leaves_the_tokens_own_claim_in_force(self) -> None:
        with _node(lambda _: httpx.Response(200, json={"role": "member"})):
            result = await fetch_caller_role(_request(_BEARER), _config_service())
        assert result.knowledge_limit_given is False

    @pytest.mark.parametrize("bad", ["everything", ["app-1"], 7, True])
    async def test_an_unreadable_limit_fails_closed(self, bad) -> None:
        """Taking a malformed limit as "none" would widen the token to everything its owner sees."""
        with _node(lambda _: httpx.Response(200, json={"role": "member", "knowledgeLimit": bad})):
            result = await fetch_caller_role(_request(_BEARER), _config_service())
        assert result == CallerRole(CallerRoleStatus.UNKNOWN)

    async def test_forwards_only_the_authorization_header(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"role": "member"})

        headers = {
            "Authorization": "Bearer caller-token",
            "X-Organization-Id": "org-1",
            "Cookie": "refreshToken=long-lived",
            "X-Is-Admin": "true",
            "Host": "attacker.example",
        }
        with _node(handler):
            await fetch_caller_role(_request(headers), _config_service())

        sent = seen[0].headers
        assert sent["authorization"] == "Bearer caller-token"
        assert "cookie" not in sent
        assert "x-organization-id" not in sent
        assert "x-is-admin" not in sent
        assert sent["host"] == "nodejs:3000"
        assert "x-pipeshub-mcp-relay" not in sent

    async def test_forwards_the_mcp_relay_header(self) -> None:
        # Node accepts a token issued for /mcp on the lookup only with the relay header.
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"role": "member"})

        headers = {"Authorization": "Bearer caller-token", "X-Pipeshub-Mcp-Relay": "relay-1"}
        with _node(handler):
            await fetch_caller_role(_request(headers), _config_service())

        assert seen[0].headers["x-pipeshub-mcp-relay"] == "relay-1"

    async def test_a_relay_header_outside_ascii_is_not_sent_on(self) -> None:
        # The HTTP client cannot encode it; Node judges the call without it (a real relay header is a JWT, so ASCII).
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"role": "member"})

        headers = {"Authorization": "Bearer caller-token", "X-Pipeshub-Mcp-Relay": "caf\xe9"}
        with _node(handler):
            result = await fetch_caller_role(_request(headers), _config_service())

        assert result.status is CallerRoleStatus.VALID
        assert seen[0].headers["authorization"] == "Bearer caller-token"
        assert "x-pipeshub-mcp-relay" not in seen[0].headers

    async def test_carries_a_caller_role_service_token_for_nodes_rate_limiter(self):
        seen: list = []
        request = _request({**_BEARER, "X-Service-Authorization": "Bearer from-the-client"})
        with _node(_seen_by_node(seen)):
            await fetch_caller_role(request, _config_with_secret())

        header = seen[0].headers[SERVICE_AUTHORIZATION_HEADER]
        assert header != "Bearer from-the-client"
        claims = jwt.decode(header.removeprefix("Bearer "), _SCOPED_SECRET, algorithms=["HS256"])
        assert claims["scopes"] == [TokenScopes.CALLER_ROLE.value]
        assert claims["exp"] - claims["iat"] <= 300

    async def test_without_the_secret_the_lookup_still_goes_out(self):
        seen: list = []
        with _node(_seen_by_node(seen)):
            result = await fetch_caller_role(_request(_BEARER), _config_service())

        assert result == CallerRole(CallerRoleStatus.VALID, "member")
        assert SERVICE_AUTHORIZATION_HEADER not in seen[0].headers

    async def test_a_stored_secret_that_cannot_be_read_is_an_error_not_no_secret(self) -> None:
        # A wrong SECRET_KEY: every admin gate must answer 503, never "not an administrator".
        from app.utils.encryption.encryption_service import SecretUnavailable

        config_service = _config_with_secret()
        values = config_service.get_config.side_effect

        def unreadable(key: str, **kwargs: object) -> object:
            if key == config_node_constants.SECRET_KEYS.value:
                raise SecretUnavailable(key, "tag_failure")
            return values(key, **kwargs)

        config_service.get_config = AsyncMock(side_effect=unreadable)
        handler = MagicMock()
        with _node(handler), pytest.raises(SecretUnavailable):
            await fetch_caller_role(_request(_BEARER), config_service)
        handler.assert_not_called()

    @pytest.mark.parametrize(
        "headers",
        [{}, {"Cookie": "refreshToken=long-lived"}],
        ids=["no-headers", "cookie-only"],
    )
    async def test_without_a_bearer_token_node_is_not_called(self, headers):
        handler = MagicMock()
        with _node(handler):
            result = await fetch_caller_role(_request(headers), _config_service())
        assert result == CallerRole(CallerRoleStatus.UNKNOWN)
        handler.assert_not_called()

    async def test_falls_back_to_default_endpoint_when_config_is_unreadable(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"role": "member"})

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(side_effect=RuntimeError("etcd down"))
        with _node(handler):
            await fetch_caller_role(_request(_BEARER), config_service)

        default = DefaultEndpoints.NODEJS_ENDPOINT.value.rstrip("/")
        assert str(seen[0].url) == f"{default}{CALLER_ROLE_PATH}"

    async def test_uses_nodes_iam_endpoint_when_nodejs_is_not_configured(self) -> None:
        """Helm runs Node on 3001; only the endpoints Node itself writes know that."""
        seen: list = []
        with _node(_seen_by_node(seen)):
            await fetch_caller_role(
                _request(_BEARER),
                _config_service({"iam": {"endpoint": "http://localhost:3001"}}),
            )
        assert str(seen[0].url) == f"http://localhost:3001{CALLER_ROLE_PATH}"

    async def test_trailing_slash_in_configured_endpoint(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"role": "member"})

        with _node(handler):
            await fetch_caller_role(
                _request(_BEARER), _config_service({"nodejs": {"endpoint": f"{_NODE}/"}})
            )
        assert str(seen[0].url) == f"{_NODE}{CALLER_ROLE_PATH}"


class TestNormalizeAuthRole:
    def test_admin_variants(self):
        assert normalize_auth_role(" Admin ") == "admin"

    @pytest.mark.parametrize("value", [None, "", "member", "superadmin", True, 1])
    def test_everything_else_is_member(self, value):
        assert normalize_auth_role(value) == "member"


_LIVE = CallerRole(CallerRoleStatus.VALID, "member")
_ENDED = CallerRole(CallerRoleStatus.REJECTED)
_UNSURE = CallerRole(CallerRoleStatus.UNKNOWN)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class TestCallerRoleCache:
    async def test_a_fresh_answer_can_be_required_and_is_still_kept(self) -> None:
        cache = CallerRoleCache(ttl_seconds=30.0, max_entries=10)
        lookup = AsyncMock(side_effect=[_LIVE, _ENDED, _LIVE])

        assert await cache.get("tok", lookup) == _LIVE
        assert await cache.get("tok", lookup, use_cached=False) == _ENDED  # asked again though a fresh answer is held
        assert await cache.get("tok", lookup) == _ENDED  # and the newer answer is the one kept
        assert lookup.await_count == 2

    async def test_dropping_the_answers_keeps_a_lookup_in_flight_shared(self) -> None:
        cache = CallerRoleCache(ttl_seconds=30.0, max_entries=10)
        await cache.get("other", AsyncMock(return_value=_LIVE))
        release = asyncio.Event()
        started = asyncio.Event()
        calls = 0

        async def slow() -> CallerRole:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return _LIVE

        fallback = AsyncMock(return_value=_ENDED)  # a second lookup would answer differently
        joined = asyncio.Event()
        waits = 0
        real_shield = asyncio.shield

        def shield(task: asyncio.Future[CallerRole]) -> asyncio.Future[CallerRole]:
            nonlocal waits
            waits += 1
            if waits == 2:  # the second caller reaches the wait on the lookup in flight
                joined.set()
            return real_shield(task)

        second: asyncio.Future[CallerRole] | None = None
        with patch("app.api.middlewares.caller_role.asyncio.shield", side_effect=shield):
            first = asyncio.ensure_future(cache.get("tok", slow))
            try:
                await started.wait()  # the first lookup is in flight
                cache.drop_answers()
                second = asyncio.ensure_future(cache.get("tok", fallback))
                await asyncio.wait_for(joined.wait(), 5)
                assert not second.done()
                fallback.assert_not_awaited()
            finally:
                release.set()
        assert await first == _LIVE
        assert second is not None
        assert await second == _LIVE
        assert calls == 1
        fallback.assert_not_awaited()
        again = AsyncMock(return_value=_ENDED)
        assert await cache.get("other", again) == _ENDED  # the remembered answer was dropped
        again.assert_awaited_once()

    async def test_answer_is_reused_until_it_expires(self):
        clock = _Clock()
        cache = CallerRoleCache(ttl_seconds=2.0, max_entries=10, clock=clock)
        lookup = AsyncMock(side_effect=[_LIVE, _ENDED])

        assert await cache.get("tok", lookup) == _LIVE
        clock.now += 1.9
        assert await cache.get("tok", lookup) == _LIVE
        clock.now += 0.2
        # The session ended meanwhile; once the reused answer lapses, that shows.
        assert await cache.get("tok", lookup) == _ENDED
        assert lookup.await_count == 2

    async def test_unknown_is_asked_again(self):
        cache = CallerRoleCache(ttl_seconds=30.0, max_entries=10)
        lookup = AsyncMock(side_effect=[_UNSURE, _LIVE])

        assert await cache.get("tok", lookup) == _UNSURE
        assert await cache.get("tok", lookup) == _LIVE

    async def test_tokens_do_not_share_answers(self):
        cache = CallerRoleCache(ttl_seconds=30.0, max_entries=10)
        await cache.get("live", AsyncMock(return_value=_LIVE))
        assert await cache.get("ended", AsyncMock(return_value=_ENDED)) == _ENDED

    async def test_oldest_answer_is_dropped_past_the_limit(self):
        cache = CallerRoleCache(ttl_seconds=30.0, max_entries=2)
        for token in ("a", "b", "c"):
            await cache.get(token, AsyncMock(return_value=_LIVE))

        lookup = AsyncMock(return_value=_LIVE)
        await cache.get("c", lookup)
        lookup.assert_not_awaited()
        await cache.get("a", lookup)
        lookup.assert_awaited_once()

    async def test_token_is_not_kept_in_the_clear(self):
        cache = CallerRoleCache(ttl_seconds=30.0, max_entries=10)
        await cache.get("secret-token", AsyncMock(return_value=_LIVE))
        assert "secret-token" not in repr(cache.__dict__)

    async def test_a_cancelled_waiter_leaves_the_shared_lookup_running(self):
        cache = CallerRoleCache(ttl_seconds=30.0, max_entries=10)
        release = asyncio.Event()

        async def slow_lookup() -> CallerRole:
            await release.wait()
            return _LIVE

        first = asyncio.ensure_future(cache.get("tok", slow_lookup))
        second = asyncio.ensure_future(cache.get("tok", AsyncMock(return_value=_ENDED)))
        await asyncio.sleep(0)
        first.cancel()
        release.set()

        assert await second == _LIVE
        with pytest.raises(asyncio.CancelledError):
            await first

    async def test_a_failed_lookup_is_not_left_in_flight(self):
        cache = CallerRoleCache(ttl_seconds=30.0, max_entries=10)
        with pytest.raises(RuntimeError):
            await cache.get("tok", AsyncMock(side_effect=RuntimeError("boom")))
        assert await cache.get("tok", AsyncMock(return_value=_LIVE)) == _LIVE


class TestFetchOwnIdentity:
    async def test_the_token_names_exactly_the_user_and_org_asked_about(self) -> None:
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"_id": "u1", "orgId": "o1", "email": "a@example.com"})

        with _node(handler):
            body = await caller_role.fetch_own_identity(_config_with_secret(), "o1", "u1", "/api/v1/users/internal/u1")

        assert body == {"_id": "u1", "orgId": "o1", "email": "a@example.com"}
        (request,) = seen
        assert str(request.url) == f"{_NODE}/api/v1/users/internal/u1"
        token = request.headers["authorization"].removeprefix("Bearer ")
        claims = jwt.decode(token, _SCOPED_SECRET, algorithms=["HS256"])
        assert (claims["userId"], claims["orgId"], claims["scopes"]) == ("u1", "o1", [TokenScopes.USER_LOOKUP.value])

    async def test_no_live_record_is_none(self) -> None:
        with _node(lambda _request: httpx.Response(404, json={"error": "not found"})):
            assert await caller_role.fetch_own_identity(_config_with_secret(), "o1", "u1", "/api/v1/org/internal") is None

    async def test_any_other_answer_raises(self) -> None:
        with _node(lambda _request: httpx.Response(500)), pytest.raises(httpx.HTTPStatusError):
            await caller_role.fetch_own_identity(_config_with_secret(), "o1", "u1", "/api/v1/org/internal")

    async def test_without_the_scoped_secret_nothing_is_sent(self) -> None:
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={})
        with _node(lambda _request: pytest.fail("no request expected")), pytest.raises(RuntimeError):
            await caller_role.fetch_own_identity(config_service, "o1", "u1", "/api/v1/org/internal")


class TestRepeatsACredentialHeader:
    """Raw pairs, as a server delivers them: ASGI header names are lower case."""

    @pytest.mark.parametrize(
        "pairs",
        [
            [],
            [("authorization", "Bearer a")],
            [("x-pipeshub-mcp-relay", "r")],
            [("authorization", "Bearer a"), ("x-pipeshub-mcp-relay", "r")],
            [("authorization", "Bearer a"), ("accept", "a/b"), ("accept", "c/d")],
            [("cookie", "a=1"), ("cookie", "b=2")],
        ],
        ids=["none", "one_authorization", "one_relay", "one_of_each", "other_header_repeated", "cookie_repeated"],
    )
    def test_each_credential_header_at_most_once_is_not_a_repeat(self, pairs) -> None:
        assert repeats_a_credential_header(_headers(pairs)) is False

    @pytest.mark.parametrize(
        "pairs",
        [
            [("authorization", "Bearer a"), ("authorization", "Bearer b")],
            [("authorization", "Bearer a"), ("authorization", "Bearer a")],
            [("authorization", "Bearer a"), ("authorization", "")],
            [("authorization", "Bearer a"), ("x-pipeshub-mcp-relay", "r1"), ("x-pipeshub-mcp-relay", "r2")],
        ],
        ids=["two_values", "same_value_twice", "second_copy_empty", "relay_twice"],
    )
    def test_a_credential_header_sent_twice_is_a_repeat(self, pairs) -> None:
        assert repeats_a_credential_header(_headers(pairs)) is True


def _headers(pairs: list[tuple[str, str]]) -> Headers:
    return Headers(raw=[(name.encode(), value.encode()) for name, value in pairs])
