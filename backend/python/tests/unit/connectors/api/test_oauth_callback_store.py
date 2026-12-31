"""The connector OAuth callback when our own store fails after the checks, and when two callbacks carry one code.

The real ``handle_oauth_callback`` over HTTP, the real ``ConnectorRegistry`` on a recording graph, the real
``OAuthProvider`` and the real ``ConfigurationService`` (so a read that does not ask the store to raise is caught) on an
in-memory key-value store that copies like Redis or etcd and fails on chosen calls by count. Only the provider's code
exchange is a fake. Concurrent callbacks are ordered with events, never with sleeps.
"""
from __future__ import annotations

import asyncio
import copy
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI, Request

from app.api.middlewares.request_log import install_request_logging
from app.config.configuration_service import ConfigurationService
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.connectors.api import router as routes
from app.connectors.core.base.token_service import oauth_service
from app.connectors.core.base.user_access import get_workspace_name
from app.connectors.core.registry.connector_registry import ConnectorRegistry
from tests.support.log_capture import failure_line
from tests.unit.connectors.api.test_oauth_callback_logging import (
    CONFIG_PATH,
    CONNECTOR_ID,
    PATH,
    _state,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

LOGGER = "app.test.oauth_callback_store"
EVENT = "http.request.end"
OLD = {"access_token": "at-old", "refresh_token": "rt-old"}
NEW = {"access_token": "at-new", "refresh_token": "rt-new"}
CLAIMS = "/services/oauth/code-claims/"


class FlakyKV(InMemoryKeyValueStore):
    """Copies on read and write. ``fail_reads`` are the 1-based reads of CONFIG_PATH that raise (1: the route's,
    2: ``handle_callback``'s); the writes that save NEW, or make a claim, raise when asked."""

    def __init__(self) -> None:
        super().__init__(logging.getLogger(LOGGER))
        self.reads = 0
        self.fail_reads: set[int] = set()
        self.fail_credentials_save = False
        self.fail_claim = False

    async def get_key(self, key: str, *, raise_on_error: bool = False) -> Any:  # noqa: ANN401
        if key == CONFIG_PATH:
            self.reads += 1
            if self.reads in self.fail_reads:
                raise ConnectionError("kv down")
        return copy.deepcopy(await super().get_key(key))

    async def create_key(self, key: str, value: Any, overwrite: bool = True, ttl: int | None = None) -> bool:  # noqa: ANN401
        saves_new = isinstance(value, dict) and (value.get("credentials") or {}).get("access_token") == NEW["access_token"]
        if (self.fail_credentials_save and saves_new) or (self.fail_claim and key.startswith(CLAIMS)):
            raise ConnectionError("kv down")
        return await super().create_key(key, copy.deepcopy(value), overwrite, ttl)

    async def compare_and_set(self, key: str, expected_raw: bytes | None, new_value: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        """The read-modify-write's write (update_config): fails as create_key does."""
        saves_new = isinstance(new_value, dict) and (new_value.get("credentials") or {}).get("access_token") == NEW["access_token"]
        if self.fail_credentials_save and saves_new:
            raise ConnectionError("kv down")
        return await super().compare_and_set(key, expected_raw, copy.deepcopy(new_value), **kwargs)

    def saved(self) -> dict[str, Any]:
        return self.store[CONFIG_PATH].value


class RecordingGraph:
    def __init__(self) -> None:
        self.doc = {"_key": CONNECTOR_ID, "type": "Custom OAuth", "scope": "team", "createdBy": "u1", "orgId": "o1",
                    "authType": "OAUTH", "isAuthenticated": True, "updatedAtTimestamp": 1}
        self.flags: list[bool] = []
        self.fail_writes = False

    async def get_document(
        self, key: str, _collection: str, transaction: object = None, *, raise_on_error: bool = False
    ) -> dict[str, Any] | None:
        return dict(self.doc) if key == self.doc["_key"] else None

    async def update_node(self, key: str, _collection: str, updates: dict[str, Any], transaction: object = None) -> bool:
        if self.fail_writes:
            raise ConnectionError("graph down")
        self.flags.append(updates["isAuthenticated"])
        self.doc.update(updates)
        return True  # as every store answers for a node it found

    async def update_node_fields_if(
        self, key: str, _collection: str, updates: dict[str, Any], conditions: Any, transaction: object = None,  # noqa: ANN401
        *, unset: Any = (),  # noqa: ANN401
    ) -> bool:
        from app.services.graph_db.conditions import holds

        if self.fail_writes:
            raise ConnectionError("graph down")
        if not all(holds(c, self.doc) for c in conditions):
            return False
        self.flags.append(updates["isAuthenticated"])
        self.doc.update(updates)
        for field in unset:
            self.doc.pop(field, None)
        return True


class _Container:
    def __init__(self, config: ConfigurationService, graph: RecordingGraph) -> None:
        self._config, self._graph = config, graph

    def logger(self) -> logging.Logger:
        return logging.getLogger(LOGGER)

    def config_service(self) -> ConfigurationService:
        return self._config

    async def data_store(self) -> MagicMock:
        return MagicMock(graph_provider=self._graph)


class World:
    def __init__(self, client: httpx.AsyncClient, kv: FlakyKV, graph: RecordingGraph,
                 config: ConfigurationService) -> None:
        self.client, self.kv, self.graph, self.config = client, kv, graph, config

    async def callback(self) -> dict[str, Any]:
        response = await self.client.get(
            PATH, params={"base_url": "https://app.example", "code": "auth-code", "state": _state()})
        assert response.status_code == 200
        return response.json()


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> AsyncIterator[World]:
    caplog.set_level(logging.INFO, logger="app")
    monkeypatch.setenv("SECRET_KEY", "oauth-callback-store-test-key-of-32-chars")
    monkeypatch.setattr(routes, "_get_settings_base_path", AsyncMock(return_value="/settings/connectors"))
    monkeypatch.setattr(routes, "check_beta_connector_access", AsyncMock())
    refresh = MagicMock(get_token_refresh_service=MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("app.connectors.core.base.token_service.startup_service.startup_service", refresh)
    kv, graph = FlakyKV(), RecordingGraph()
    config = ConfigurationService(logging.getLogger(LOGGER), kv)
    await kv.create_key(CONFIG_PATH, {
        "auth": {"clientId": "cid-123456789", "clientSecret": "cs-secret", "redirectUri": "https://app.example/cb",
                 "authorizeUrl": "https://idp.example/authorize", "tokenUrl": "https://idp.example/token"},
        "oauth": {"state": "orig", "used_codes": []},
        "credentials": OLD,  # signed in before: this callback is a re-authentication
    })
    container = _Container(config, graph)
    registry = ConnectorRegistry(container)
    registry._connectors["Custom OAuth"] = {"appGroup": "Custom", "config": {}}
    app = FastAPI()

    @app.middleware("http")
    async def authenticate(request: Request, call_next: Callable[..., Any]) -> Any:  # noqa: ANN401
        request.state.user = {"userId": "u1", "orgId": "o1", "role": "admin"}
        return await call_next(request)

    install_request_logging(app)
    app.container = container
    app.state.connector_registry = registry
    app.state.graph_provider = AsyncMock()
    app.add_api_route(PATH, routes.handle_oauth_callback, methods=["GET"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield World(client, kv, graph, config)
    await config.close()


def _exchange(monkeypatch: pytest.MonkeyPatch, answer: Callable[[int], Any]) -> list[int]:
    """Replace the provider's code exchange with ``answer(n)`` for the n-th exchange (0-based); returns the calls."""
    calls: list[int] = []

    async def exchange(_self: oauth_service.OAuthProvider, code: str, state: str | None = None,
                       code_verifier: str | None = None) -> oauth_service.OAuthToken:
        calls.append(len(calls))
        return await answer(calls[-1])

    monkeypatch.setattr(oauth_service.OAuthProvider, "exchange_code_for_token", exchange)
    return calls


async def _new_token(_n: int) -> oauth_service.OAuthToken:
    return oauth_service.OAuthToken.from_dict(NEW)


def _invalid_grant() -> oauth_service.OAuthTokenRequestError:
    return oauth_service.OAuthTokenRequestError("Token request failed with status 400", status=400,
                                                error_code="invalid_grant")


def _raising_read(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    read = world.config.get_config

    async def failing(key: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if key == CONFIG_PATH:
            raise ConnectionError("kv down")
        return await read(key, *args, **kwargs)

    monkeypatch.setattr(world.config, "get_config", failing)


OUTAGES: dict[str, Callable[[World, pytest.MonkeyPatch], None]] = {
    "config-read-raises": _raising_read,
    "route-config-read-fails": lambda w, _m: w.kv.fail_reads.add(1),
    "callback-config-read-fails": lambda w, _m: w.kv.fail_reads.add(2),
    "code-claim-fails": lambda w, _m: setattr(w.kv, "fail_claim", True),
    "credentials-save-fails": lambda w, _m: setattr(w.kv, "fail_credentials_save", True),
    "graph-success-write-fails": lambda w, _m: setattr(w.graph, "fail_writes", True),
}


@pytest.mark.parametrize("case", list(OUTAGES))
async def test_an_outage_of_our_store_after_the_checks_is_temporarily_unavailable_and_changes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, case: str,
) -> None:
    _exchange(monkeypatch, _new_token)
    OUTAGES[case](world, monkeypatch)

    body = await world.callback()

    assert (body["success"], body["error"]) == (False, "temporarily_unavailable")
    assert "try again" in body["error_message"]
    assert body["redirect_url"].endswith("oauth_error=temporarily_unavailable")
    assert (world.graph.flags, world.graph.doc["isAuthenticated"]) == ([], True)
    fields = failure_line(caplog.records, EVENT, "unavailable", logging.WARNING)
    assert (fields["reason"], fields["connector_id"], fields["error_type"]) == (
        "temporarily_unavailable", CONNECTOR_ID, "OAuthStoreUnavailableError")
    saved = world.kv.saved()
    if case == "graph-success-write-fails":  # the credentials were saved before the graph failed
        assert (saved["credentials"]["access_token"], saved["oauth"]) == ("at-new", {"used_codes": ["auth-code"]})
    else:
        assert (saved["credentials"], saved["oauth"]) == (OLD, {"state": "orig", "used_codes": []})


async def test_after_a_graph_outage_the_same_callback_completes_the_sign_in(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _exchange(monkeypatch, _new_token)
    world.graph.fail_writes = True
    assert (await world.callback())["error"] == "temporarily_unavailable"
    world.graph.fail_writes = False

    body = await world.callback()

    assert body["success"] is True
    assert world.graph.flags == [True]
    assert calls == [0]  # the saved token was reused, not exchanged again


async def test_a_reload_after_a_failed_token_save_is_told_to_start_again_and_changes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _exchange(monkeypatch, _new_token)
    world.kv.fail_credentials_save = True
    assert (await world.callback())["error"] == "temporarily_unavailable"
    world.kv.fail_credentials_save = False

    body = await world.callback()  # the code is spent at the provider, and its claim still stands

    assert (body["success"], body["error"]) == (False, "server_error")
    assert "start a new sign-in" in body["error_message"] and "another window" not in body["error_message"]
    assert calls == [0]
    assert world.graph.flags == []
    assert (world.kv.saved()["credentials"], world.kv.saved()["oauth"]) == (OLD, {"state": "orig", "used_codes": []})


async def test_a_genuine_provider_refusal_still_signs_the_connector_out(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse(_n: int) -> oauth_service.OAuthToken:
        raise _invalid_grant()

    _exchange(monkeypatch, refuse)

    body = await world.callback()

    assert (body["success"], body["error"]) == (False, "server_error")
    assert world.graph.flags == [False]
    assert world.kv.saved()["oauth"]["used_codes"] == ["auth-code"]


async def test_a_failed_re_authentication_that_is_repeated_never_reports_the_earlier_account_as_connected(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _exchange(monkeypatch, lambda _n: _refused())
    await world.callback()

    body = await world.callback()  # the browser refreshes the page of the failed sign-in

    assert (calls, body["success"]) == ([0], False)
    assert "already been used" in body["error_message"]
    assert world.graph.flags == [False]
    assert world.kv.saved()["credentials"] == OLD


@pytest.mark.parametrize("meanwhile", [
    {"credentials": NEW, "oauth": {"used_codes": ["auth-code"]}},  # another callback finished this sign-in
    {"oauth": {"state": "newer", "used_codes": []}},  # the user started a new one
], ids=["finished", "started again"])
async def test_a_failed_exchange_does_not_undo_what_was_saved_while_it_ran(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, meanwhile: dict[str, Any],
) -> None:
    async def refuse(_n: int) -> oauth_service.OAuthToken:
        await world.config.update_config(CONFIG_PATH, lambda current: {**current, **meanwhile})
        raise _invalid_grant()

    _exchange(monkeypatch, refuse)

    body = await world.callback()

    assert (body["success"], body["error"]) == (False, "server_error")
    assert "check that the right account is connected" in body["error_message"]
    saved = world.kv.saved()
    assert {name: saved[name] for name in meanwhile} == meanwhile
    # The connector is the other sign-in's now: this one's failure does not sign it out.
    assert (world.graph.flags, world.graph.doc["isAuthenticated"]) == ([], True)
    failure_line(caplog.records, EVENT, "bad_request", logging.WARNING)


@pytest.mark.parametrize("meanwhile", [
    {"oauth": {"state": "newer", "used_codes": []}},  # the user started another sign-in
    {"credentials": {"access_token": "at-newer"}, "oauth": {"used_codes": ["newer-code"]}},  # and finished it
], ids=["started again", "finished"])
async def test_a_granted_exchange_does_not_replace_a_newer_sign_in(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, meanwhile: dict[str, Any],
) -> None:
    async def grant(_n: int) -> oauth_service.OAuthToken:
        await world.config.update_config(CONFIG_PATH, lambda current: {**current, **meanwhile})
        return await _new_token(0)

    _exchange(monkeypatch, grant)

    body = await world.callback()

    assert (body["success"], body["error"]) == (False, "server_error")
    assert "check that the right account is connected" in body["error_message"]
    saved = world.kv.saved()
    assert saved["credentials"] == meanwhile.get("credentials", OLD)
    assert saved["oauth"] == meanwhile["oauth"]
    assert (world.graph.flags, world.graph.doc["isAuthenticated"]) == ([], True)
    failure_line(caplog.records, EVENT, "bad_request", logging.WARNING)


async def test_a_granted_exchange_does_not_bring_back_a_removed_record(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def grant(_n: int) -> oauth_service.OAuthToken:
        await world.config.delete_config(CONFIG_PATH)
        return await _new_token(0)

    _exchange(monkeypatch, grant)

    assert (await world.callback())["success"] is False
    assert CONFIG_PATH not in world.kv.store


async def test_a_save_that_reads_itself_back_after_a_lost_answer_is_saved(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _exchange(monkeypatch, _new_token)
    swap, lost = world.kv.compare_and_set, []

    async def answer_lost(key: str, expected: bytes | None, value: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        landed = await swap(key, expected, value, **kwargs)
        if key == CONFIG_PATH and landed and not lost:
            lost.append(True)
            return False
        return landed

    monkeypatch.setattr(world.kv, "compare_and_set", answer_lost)

    assert (await world.callback())["success"] is True
    assert lost
    assert world.kv.saved()["credentials"]["access_token"] == NEW["access_token"]


@pytest.mark.parametrize("finishes", ["before the connector is read", "after its sign-in is checked"])
async def test_a_sign_in_that_finishes_after_the_failed_one_is_recorded_stays_signed_in(
    world: World, monkeypatch: pytest.MonkeyPatch, finishes: str,
) -> None:
    """The failed code is noted while its sign-in is still the current one; a newer sign-in then finishes before the
    connector is marked signed out."""
    _exchange(monkeypatch, lambda _n: _refused())
    failed = []

    async def newer_sign_in() -> None:
        if failed:
            return
        failed.append(True)
        await world.config.update_config(
            CONFIG_PATH, lambda current: {**current, "credentials": NEW, "oauth": {"used_codes": ["newer-code"]}})
        world.graph.doc.update({"isAuthenticated": True, "updatedAtTimestamp": 2})

    if finishes == "before the connector is read":
        mark = oauth_service.OAuthProvider._mark_code_used

        async def marked(self: oauth_service.OAuthProvider, oauth_data: dict[str, Any]) -> bool:
            current = await mark(self, oauth_data)
            await newer_sign_in()
            return current

        monkeypatch.setattr(oauth_service.OAuthProvider, "_mark_code_used", marked)
    else:
        def late(write: Any) -> Any:  # noqa: ANN401
            async def written(*args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
                await newer_sign_in()
                return await write(*args, **kwargs)

            return written

        for name in ("update_node_fields_if", "update_node"):
            monkeypatch.setattr(world.graph, name, late(getattr(world.graph, name)))

    assert (await world.callback())["success"] is False
    assert failed
    assert (world.graph.flags, world.graph.doc["isAuthenticated"]) == ([], True)
    assert world.kv.saved()["credentials"] == NEW


async def test_a_crash_after_the_save_signs_out_only_while_that_sign_in_is_the_stored_one(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two finished sign-ins both leave no state behind: their used codes tell them apart."""
    _exchange(monkeypatch, _new_token)
    newer = {"access_token": "at-newer", "refresh_token": "rt-newer"}

    async def crash(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        await world.config.update_config(
            CONFIG_PATH, lambda current: {**current, "credentials": newer, "oauth": {"used_codes": ["newer-code"]}})
        raise RuntimeError("crash")

    monkeypatch.setattr(routes, "notify_connector_permissions_changed", crash)

    assert (await world.callback())["success"] is False
    assert world.kv.saved()["credentials"] == newer
    assert (world.graph.flags, world.graph.doc["isAuthenticated"]) == ([True], True)


async def test_an_unrelated_change_of_the_connector_does_not_keep_a_failed_sign_in_signed_in(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _exchange(monkeypatch, lambda _n: _refused())
    write, changed = world.graph.update_node_fields_if, []

    async def renamed_once(*args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        if not changed:
            changed.append(True)
            world.graph.doc.update({"name": "renamed", "updatedAtTimestamp": 2})
        return await write(*args, **kwargs)

    monkeypatch.setattr(world.graph, "update_node_fields_if", renamed_once)

    assert (await world.callback())["success"] is False
    assert (world.graph.flags, world.graph.doc["isAuthenticated"], world.graph.doc["name"]) == ([False], False, "renamed")


async def test_a_failed_exchange_whose_store_cannot_say_who_signed_in_last_signs_nobody_out(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    async def refuse(_n: int) -> oauth_service.OAuthToken:
        monkeypatch.setattr(world.config, "update_config", AsyncMock(side_effect=ConnectionError("kv down")))
        raise _invalid_grant()

    _exchange(monkeypatch, refuse)

    body = await world.callback()

    assert (body["success"], body["error"]) == (False, "temporarily_unavailable")
    assert (world.graph.flags, world.graph.doc["isAuthenticated"]) == ([], True)
    failure_line(caplog.records, EVENT, "unavailable", logging.WARNING)


async def _concurrently(world: World, first: Callable[[], Any], second: Callable[[], Any],
                        monkeypatch: pytest.MonkeyPatch) -> tuple[list[dict[str, Any]], list[int]]:
    """Two callbacks with one code. The first exchange waits until the other callback reached its exchange or
    answered; a second exchange (only possible without the claim) waits until a callback answered. These pin the
    ordering, not atomicity: the in-memory store never yields mid-claim, so that is the store's create-once, pinned
    by test_oauth_service.py's claim test."""
    other_moved, someone_answered = asyncio.Event(), asyncio.Event()

    async def answer(n: int) -> oauth_service.OAuthToken:
        if n == 0:
            await other_moved.wait()
            return await first()
        other_moved.set()
        await someone_answered.wait()
        return await second()

    calls = _exchange(monkeypatch, answer)

    async def call() -> dict[str, Any]:
        body = await world.callback()
        other_moved.set()
        someone_answered.set()
        return body

    bodies = await asyncio.wait_for(asyncio.gather(call(), call()), timeout=20)  # a deadlock guard, not a timing
    return list(bodies), calls


async def _refused() -> oauth_service.OAuthToken:
    raise _invalid_grant()


async def test_two_callbacks_with_one_code_keep_the_winners_credentials(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def accepted() -> oauth_service.OAuthToken:
        return oauth_service.OAuthToken.from_dict(NEW)

    bodies, calls = await _concurrently(world, accepted, _refused, monkeypatch)

    assert calls == [0]
    (loser,) = [b for b in bodies if not b["success"]]
    assert loser["error"] == "server_error" and "already submitted" in loser["error_message"]
    assert world.graph.flags == [True]
    saved = world.kv.saved()
    assert (saved["credentials"]["access_token"], saved["oauth"]) == ("at-new", {"used_codes": ["auth-code"]})


async def test_two_callbacks_with_one_code_whose_exchange_is_refused_sign_out_once(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bodies, calls = await _concurrently(world, _refused, _refused, monkeypatch)

    assert calls == [0]
    assert [b["success"] for b in bodies] == [False, False]
    assert world.graph.flags == [False]
    assert world.kv.saved()["credentials"] == OLD


async def test_a_sign_in_clears_the_revoked_time_and_then_drops_the_connectors_caches(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hide-when-off connector whose credentials were revoked serves again once signed in: the caches keyed on it go,
    after the cleared revoked time is written, never before (a read between would cache the old answer again)."""
    _exchange(monkeypatch, _new_token)
    world.graph.doc["credentialsRevokedAt"] = 5
    seen: list[dict[str, Any]] = []

    async def notify(connector_id: str, org_id: str | None = None) -> None:
        seen.append({"args": (connector_id, org_id), "revoked": world.graph.doc.get("credentialsRevokedAt", "absent")})

    monkeypatch.setattr(routes, "notify_connector_permissions_changed", notify)

    assert (await world.callback())["success"] is True
    assert seen == [{"args": (CONNECTOR_ID, "o1"), "revoked": None}]


async def test_a_sign_in_removes_a_switch_off_notice_still_owed_in_the_same_write(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switched off for the revoked sign-in this replaces, with its notice not yet sent: the owner signs in, so the notice that
    it is off must never follow. Removed with the revoked time, in the one statement, and not left null."""
    _exchange(monkeypatch, _new_token)
    monkeypatch.setattr(routes, "notify_connector_permissions_changed", AsyncMock())
    world.graph.doc.update({"credentialsRevokedAt": 5, "isAuthenticated": False, "switchOffNoticePendingAt": 6})

    assert (await world.callback())["success"] is True
    assert "switchOffNoticePendingAt" not in world.graph.doc
    assert (world.graph.doc["isAuthenticated"], world.graph.doc.get("credentialsRevokedAt")) == (True, None)


async def test_a_sign_in_whose_write_fails_drops_no_caches(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _exchange(monkeypatch, _new_token)
    world.graph.fail_writes = True
    notify = AsyncMock()
    monkeypatch.setattr(routes, "notify_connector_permissions_changed", notify)

    assert (await world.callback())["error"] == "temporarily_unavailable"
    notify.assert_not_awaited()


async def test_an_admin_does_not_replace_the_credentials_of_anothers_personal_connector(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _exchange(monkeypatch, _new_token)
    world.graph.doc.update(scope="personal", createdBy="u2")
    monkeypatch.setattr(ConnectorRegistry, "_can_access_connector", AsyncMock(return_value=True))  # shared with them

    response = await world.client.get(
        PATH, params={"base_url": "https://app.example", "code": "auth-code", "state": _state()})

    assert response.json()["success"] is False
    assert (calls, world.kv.saved()["credentials"]) == ([], OLD)


async def test_a_sign_in_stores_the_workspace_name_apart_from_the_credentials(
    world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def answer(_n: int) -> oauth_service.OAuthToken:
        return oauth_service.OAuthToken.from_dict({**NEW, "workspace_id": "ws-1", "workspace_name": "Acme"})

    _exchange(monkeypatch, answer)

    assert (await world.callback())["success"] is True
    assert await get_workspace_name(world.config, CONNECTOR_ID) == "Acme"
    assert "workspace_name" not in world.kv.saved()["credentials"]
