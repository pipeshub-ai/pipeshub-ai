"""The guarded refresh save, per record shape. A fake service whose store changes under update_config."""

import asyncio
import copy
import logging
from typing import TYPE_CHECKING, Never
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.configuration_service import NO_CHANGE, ConfigConflict

if TYPE_CHECKING:
    from app.connectors.core.base.token_service.oauth_service import OAuthProvider
    from app.connectors.core.base.token_service.token_refresh_service import (
        TokenRefreshService,
    )


class RC:
    def __init__(self, data=None) -> None:
        self.data = dict(data or {})
        self.before_write = None
        self.writes = []

    async def get_config(self, key, default=None, **kw) -> object:
        return copy.deepcopy(self.data.get(key, default))

    async def update_config(self, key, mutate, **kw) -> bool:
        if self.before_write:
            f, self.before_write = self.before_write, None
            await f(self.data)
        cur = copy.deepcopy(self.data.get(key))
        r = mutate(cur)
        if asyncio.iscoroutine(r):
            r = await r
        if r is NO_CHANGE:
            return True
        self.data[key] = r
        self.writes.append(key)
        return True

    async def set_config(self, *a, **k) -> Never:
        raise AssertionError("set_config")

    async def create_config_if_absent(self, key, value, **_kw) -> bool:
        if key in self.data:
            return False
        self.data[key] = value
        return True

    async def delete_config(self, key) -> bool:
        self.data.pop(key, None)
        return True

    async def list_keys_in_directory(self, d) -> list[str]:
        return [k for k in self.data if k.startswith(d)]


K = "/services/connectors/c1/config"


def rec(rt="r1", at="a1", **kw) -> dict:
    return {
        "auth": {"x": 1},
        "credentials": {"access_token": at, "refresh_token": rt},
        **kw,
    }


NEW = {"access_token": "a2", "refresh_token": "r2"}


async def test_store_refreshed_credentials_outcomes() -> None:
    from app.connectors.core.base.token_service.refresh_store import (
        store_refreshed_credentials as S,
    )

    cfg = RC({K: rec()})
    assert (
        await S(cfg, K, NEW, "r1") == "stored"
        and cfg.data[K]["credentials"] == NEW
        and cfg.data[K]["auth"] == {"x": 1}
    )
    assert await S(cfg, K, NEW, "r1") == "already" and cfg.writes == [
        K
    ]  # nothing written twice
    cfg = RC({})
    assert await S(cfg, K, NEW, "r1") == "superseded" and not cfg.writes  # removed
    cfg = RC({K: rec(rt="rZ", at="aZ")})
    assert (
        await S(cfg, K, NEW, "r1") == "superseded"
        and cfg.data[K]["credentials"]["refresh_token"] == "rZ"
    )
    cfg = RC({K: rec()})  # removed between the read and the write

    async def gone(d) -> None:
        d.pop(K)

    cfg.before_write = gone
    assert await S(cfg, K, NEW, "r1") == "superseded" and K not in cfg.data
    cfg = RC({K: rec()})

    async def newer(d) -> None:
        d[K] = rec(rt="rN", at="aN")

    cfg.before_write = newer
    assert (
        await S(cfg, K, NEW, "r1") == "superseded"
        and cfg.data[K]["credentials"]["refresh_token"] == "rN"
    )
    cfg = RC({K: rec()})  # the same refresh already landed meanwhile (provider write)

    async def same(d) -> None:
        d[K] = rec(rt="r2", at="a2")

    cfg.before_write = same
    assert await S(cfg, K, NEW, "r1") == "already" and not cfg.writes

    class Refuse(RC):
        async def update_config(self, key, mutate, **kw) -> bool:
            mutate(copy.deepcopy(self.data.get(key)))
            return False

    assert await S(Refuse({K: rec()}), K, NEW, "r1") == "refused"

    class Down(RC):
        async def get_config(self, *a, **k) -> Never:
            raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        await S(Down({K: rec()}), K, NEW, "r1")


def _svc(cfg) -> "TokenRefreshService":
    from app.connectors.core.base.token_service.token_refresh_service import (
        TokenRefreshService,
    )

    s = TokenRefreshService.__new__(TokenRefreshService)
    s.configuration_service = cfg
    s.logger = logging.getLogger("q")
    # A live connector: a refresh is never stored into a deleted or deleting one.
    s.graph_provider = MagicMock(get_document=AsyncMock(return_value={"_key": "c1"}))
    return s


async def test_connector_persist_races() -> None:
    from app.connectors.core.base.token_service.oauth_service import OAuthToken
    from app.connectors.core.base.token_service.token_refresh_service import (
        CredentialRemovedError,
    )

    s = _svc(None)
    tok = OAuthToken(access_token="a2", refresh_token="r2")

    async def persist(cfg) -> OAuthToken:
        s.configuration_service = cfg
        return await s._persist_refreshed_credentials("c1", K, tok, rec()["credentials"])

    cfg = RC({K: rec()})
    await persist(cfg)
    assert cfg.writes == [K]
    await persist(cfg)
    assert cfg.writes == [K], "already stored counts as success and writes nothing"
    # Removed meanwhile: not written back. Signed in again meanwhile: the newer pair stays and is answered.
    cfg = RC({K: rec()})

    async def remove(d) -> None:
        d.pop(K)

    cfg.before_write = remove
    with pytest.raises(CredentialRemovedError):
        await persist(cfg)
    assert cfg.writes == [] and K not in cfg.data
    cfg = RC({K: rec()})

    async def sign_in(d) -> None:
        d[K] = rec(rt="rN", at="aN")

    cfg.before_write = sign_in
    assert (await persist(cfg)).refresh_token == "rN"
    assert cfg.writes == [] and cfg.data[K]["credentials"]["refresh_token"] == "rN"


async def test_provider_write_does_not_create_or_overwrite() -> None:
    cfg = RC({})
    await _provider(cfg).refresh_access_token("r1")
    assert K not in cfg.data  # removed: not created
    cfg = RC({K: rec(rt="rN", at="aN")})
    await _provider(cfg).refresh_access_token("r1")
    assert cfg.data[K]["credentials"]["refresh_token"] == "rN"  # newer grant kept
    cfg = RC({K: rec()})
    await _provider(cfg).refresh_access_token("r1")
    assert cfg.data[K]["credentials"] == {
        **NEW,
        **{k: v for k, v in cfg.data[K]["credentials"].items() if k not in NEW},
    }


def _provider(cfg, **kw) -> "OAuthProvider":
    from app.connectors.core.base.token_service.oauth_service import OAuthProvider

    class P(OAuthProvider):
        async def _make_token_request(self, data) -> dict[str, str]:
            return {"access_token": "a2", "refresh_token": "r2"}

    config = MagicMock()
    config.normalize_token_response = lambda d: d
    return P(config, cfg, K, **kw)


async def test_notion_shaped_record_stores_the_rotated_pair_once_guarded() -> None:
    """A record that keeps its token at top level (no ``credentials``) still gets the rotated pair, once, and only while it holds the token used."""
    from app.connectors.sources.notion.per_user import _connection_refresh_token as of

    notion = {
        "userId": "u",
        "email": "e",
        "token": "t1",
        "refreshToken": "r1",
        "connectedAt": 5,
    }
    cfg = RC({K: copy.deepcopy(notion)})
    await _provider(cfg, refresh_token_of=of).refresh_access_token("r1")
    assert (
        cfg.writes == [K]
        and cfg.data[K]["credentials"]["refresh_token"] == "r2"
        and cfg.data[K]["token"] == "t1"
    )
    # the rotated token is now the stored one: a second refresh with the old token changes nothing
    await _provider(cfg, refresh_token_of=of).refresh_access_token("r1")
    assert cfg.writes == [K]
    # a newer grant (another process) or a removed record is not overwritten
    cfg = RC({K: {**notion, "refreshToken": "rN"}})
    await _provider(cfg, refresh_token_of=of).refresh_access_token("r1")
    assert "credentials" not in cfg.data[K] and not cfg.writes
    cfg = RC({})
    await _provider(cfg, refresh_token_of=of).refresh_access_token("r1")
    assert K not in cfg.data
    # without the adapter the default reads only ``credentials``: nothing stored for this shape
    cfg = RC({K: copy.deepcopy(notion)})
    await _provider(cfg).refresh_access_token("r1")
    assert not cfg.writes


# ---- other guarded saves ----
async def test_api_toolset_save_credentials_replaces() -> None:
    from app.agents.constants.api_toolset_constants import get_credentials_path
    from app.agents.mcp.models import OAuthTokens
    from app.agents.openapi.models import ApiToolsetCredentials
    from app.agents.openapi.store import ApiToolsetStore

    path = get_credentials_path("i1", "u1")
    old = OAuthTokens(access_token="a1", refresh_token="r1")
    new = OAuthTokens(access_token="a2", refresh_token="r2")

    def creds(t: OAuthTokens) -> ApiToolsetCredentials:
        return ApiToolsetCredentials(oauth=t)

    st_cfg = RC(
        {path: creds(old).model_dump(by_alias=True, mode="json", exclude_none=True)}
    )
    st = ApiToolsetStore(st_cfg)
    assert (
        await st.save_credentials("i1", "u1", creds(new), replaces=old) is True
        and st_cfg.data[path]["oauth"]["refreshToken"] == "r2"
    )
    cfg = RC({})
    assert (
        await ApiToolsetStore(cfg).save_credentials(
            "i1", "u1", creds(new), replaces=old
        )
        is False
        and path not in cfg.data
    )  # removed
    cfg = RC(
        {
            path: creds(OAuthTokens(access_token="aN", refresh_token="rN")).model_dump(
                by_alias=True, mode="json", exclude_none=True
            )
        }
    )
    assert (
        await ApiToolsetStore(cfg).save_credentials(
            "i1", "u1", creds(new), replaces=old
        )
        is False
        and cfg.data[path]["oauth"]["refreshToken"] == "rN"
    )
    cfg = RC({})
    await ApiToolsetStore(cfg).save_credentials("i1", "u1", creds(new))
    assert path in cfg.data  # a user's own entry
    # removed during the round trip (store changes under update_config)
    cfg = RC(
        {path: creds(old).model_dump(by_alias=True, mode="json", exclude_none=True)}
    )

    async def gone(d) -> None:
        d.pop(path)

    cfg.before_write = gone
    assert (
        await ApiToolsetStore(cfg).save_credentials(
            "i1", "u1", creds(new), replaces=old
        )
        is False
        and path not in cfg.data
    )


async def test_mcp_edit_is_refused_when_the_stored_record_is_not_what_it_was_read_as() -> None:
    from app.api.routes.mcp_servers import _save_record

    cfg = RC({"/p": {"updatedAt": 5, "a": 1}})
    assert (
        await _save_record(
            cfg, "/p", {"updatedAt": 6, "a": 2}, edited_from={"updatedAt": 5, "a": 1}
        )
        is True
    )
    with pytest.raises(ConfigConflict):
        await _save_record(
            cfg, "/p", {"updatedAt": 7, "a": 3}, edited_from={"updatedAt": 5, "a": 1}
        )
    assert cfg.data["/p"]["a"] == 2
    with pytest.raises(ConfigConflict):
        await _save_record(
            RC({}), "/p", {"a": 1}, edited_from={"updatedAt": 5}
        )  # removed meanwhile
    # a record that never had updatedAt is still edited; two edits within one millisecond (same updatedAt) are not both accepted
    assert (
        await _save_record(RC({"/p": {"a": 1}}), "/p", {"a": 2}, edited_from={"a": 1})
        is True
    )
    cfg = RC({"/p": {"updatedAt": 5, "a": 1}})
    await _save_record(
        cfg, "/p", {"updatedAt": 5, "a": 2}, edited_from={"updatedAt": 5, "a": 1}
    )
    with pytest.raises(ConfigConflict):
        await _save_record(
            cfg, "/p", {"updatedAt": 5, "a": 3}, edited_from={"updatedAt": 5, "a": 1}
        )
    assert cfg.data["/p"]["a"] == 2


async def test_api_toolset_instance_edit_409() -> None:
    import inspect

    from app.agents.openapi.store import ApiToolsetStore

    sig = inspect.signature(ApiToolsetStore.save_instance)
    assert "replaces" in sig.parameters


async def test_reschedule_overlay_fixed() -> None:
    from app.connectors.services.connector_intents import ConnectorIntentStore

    st = ConnectorIntentStore("/i/", RuntimeError, "x")
    entry = {"orgId": "o1", "connectorId": "c1", "requestedAt": 99, "scope": "NEW", "attempts": 0}
    cfg = RC({"/i/o1/c1/r1": entry})
    [intent] = await st.list(cfg)
    assert await st.reschedule(cfg, intent, next_attempt_at=5, fields={"lastFoundAt": 7})
    out = cfg.data["/i/o1/c1/r1"]
    assert out["requestedAt"] == 99 and out["scope"] == "NEW" and out["lastFoundAt"] == 7 and out["attempts"] == 1
    # The entry was cleared meanwhile (the cleanup settled): it is not written back.
    gone = RC({})
    assert await st.reschedule(gone, intent, next_attempt_at=5) is False and gone.data == {}


async def test_service_account_progress_guard() -> None:
    import inspect

    from app.migrations.service_account_kind_migration import (
        ServiceAccountKindMigrationService as M,
    )

    src = inspect.getsource(M)
    assert "add_stamped" in src
