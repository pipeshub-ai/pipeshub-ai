"""Lost-update check: mutators compute from `current` and answer NO_CHANGE when the assumption is gone.
A fake config service whose store is changed by a hook AFTER the caller's first read (the lost race)."""

import asyncio
import copy
import logging
from collections.abc import Callable
from typing import Never

import pytest

from app.config.configuration_service import NO_CHANGE


class RaceConfig:
    def __init__(self, data=None) -> None:
        self.data = dict(data or {})
        self.after_first_read = {}
        self.reads = {}
        self.writes = []

    async def get_config(self, key, default=None, use_cache=False, **kw) -> object:
        self.reads[key] = self.reads.get(key, 0) + 1
        v = copy.deepcopy(self.data.get(key, default))
        if key in self.after_first_read and self.reads[key] == 1:
            self.after_first_read.pop(key)(self.data)  # the other writer lands now
        return v

    async def update_config(self, key, mutate, **kw) -> bool:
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
        raise AssertionError("unconditional set_config")

    async def create_config_if_absent(self, key, value) -> bool:
        if key in self.data:
            return False
        self.data[key] = value
        return True

    async def list_keys_in_directory(self, d) -> list[str]:
        return [k for k in self.data if k.startswith(d)]

    async def delete_config(self, key) -> bool:
        self.data.pop(key, None)
        return True


# ---- MCP deauth and toolset deauth: a credential removed meanwhile is not restored ----
MCP = ["app.connectors.core.base.token_service.mcp_token_refresh_service"]
TS = ["app.connectors.core.base.token_service.toolset_token_refresh_service"]


def _cls(modname, name) -> type:
    import importlib

    return getattr(importlib.import_module(modname), name)


@pytest.mark.parametrize("mod", MCP)
@pytest.mark.parametrize("scenario", ["removed", "newer_grant_fields_kept"])
async def test_mcp_deauth(mod, scenario) -> None:
    path = "/services/mcp/i1/credentials/u1"
    cfg = RaceConfig(
        {path: {"isAuthenticated": True, "oauthTokens": {"refreshToken": "old"}}}
    )
    if scenario == "removed":
        cfg.after_first_read[path] = lambda d: d.pop(path)
    else:
        cfg.after_first_read[path] = lambda d: d[path].update(
            oauthTokens={"refreshToken": "NEW"}, extra="kept"
        )
    svc = _cls(mod, "MCPTokenRefreshService")(cfg)
    err = Exception("invalid_grant")
    for _ in range(10):
        await svc._handle_refresh_token_invalid(path, err)
        if path not in svc._invalid_refresh_failures and cfg.reads.get(path):
            break
    if scenario == "removed":
        assert path not in cfg.data, "credential restored after removal"
    else:
        assert cfg.data[path]["isAuthenticated"] is False
        assert (
            cfg.data[path]["oauthTokens"] == {"refreshToken": "NEW"}
            and cfg.data[path]["extra"] == "kept"
        ), "stale snapshot written"


@pytest.mark.parametrize("mod", TS)
async def test_toolset_deauth_removed_not_restored(mod) -> None:
    path = "/services/toolsets/i1/u1"
    cfg = RaceConfig(
        {path: {"isAuthenticated": True, "credentials": {"refresh_token": "old"}}}
    )
    cfg.after_first_read[path] = lambda d: d.pop(path)
    svc = _cls(mod, "ToolsetTokenRefreshService")(cfg)
    await svc._mark_toolset_unauthenticated(path)
    assert path not in cfg.data


@pytest.mark.parametrize("mod", TS)
def test_toolset_refresh_mutator(mod) -> None:
    m = importlib_get(mod, "_refreshed_toolset")
    new = {"credentials": {"refresh_token": "r2", "access_token": "a2"}, "updatedAt": 5}
    assert m(new, "old")(None) is NO_CHANGE  # removed
    assert (
        m(new, "old")({"credentials": {"refresh_token": "NEWER"}}) is NO_CHANGE
    )  # newer grant
    assert m(new, "old")({"credentials": None}) is NO_CHANGE
    assert m(new, "old")("junk") is NO_CHANGE
    out = m(new, "old")({"credentials": {"refresh_token": "old"}, "keep": 1})
    assert out["credentials"]["refresh_token"] == "r2" and out["keep"] == 1


def importlib_get(mod, name) -> Callable[..., Callable[[object], object]]:
    import importlib

    return getattr(importlib.import_module(mod), name)


# ---- collection epoch ----
async def test_overwrite_two_bumps_and_non_landing_write() -> None:
    from app.services.vector_db.collection_epoch import CollectionEpochs

    cfg = RaceConfig({"k": {"token": "t0"}})
    e = CollectionEpochs(cfg, logging.getLogger("q"))
    await e._overwrite("k", {"token": "t1"})
    assert cfg.data["k"] == {"token": "t1"}

    class Lost(RaceConfig):
        async def update_config(self, key, mutate, **kw) -> bool:
            mutate(copy.deepcopy(self.data.get(key)))
            return True  # claims success, writes nothing

    lost = Lost({"k": {"token": "t0"}})
    with pytest.raises(RuntimeError):
        await CollectionEpochs(lost, logging.getLogger("q"))._overwrite(
            "k", {"token": "t1"}
        )
    # the key absent and the write lost: still raises
    with pytest.raises(RuntimeError):
        await CollectionEpochs(Lost(), logging.getLogger("q"))._overwrite(
            "k", {"token": "t1"}
        )


# ---- scope generation ----
async def test_scope_generation_switch_off_never_lowered_and_malformed() -> None:
    from app.services.permissions import generation as G

    log = logging.getLogger("q")
    cfg = RaceConfig(
        {
            G.ENABLED_KEY: True,
            G.OFF_AT_KEY: {"generation": 7},
            G.GENERATION_DIR + "3": {"generation": 3},
        }
    )
    await G.init_scope_generation(cfg, log, {"SCOPE_FIELDS_ENABLED": "false"})
    print(
        "offAt after switch-off with stored 7, current 3:",
        cfg.data[G.OFF_AT_KEY],
        "enabled:",
        cfg.data[G.ENABLED_KEY],
    )
    assert cfg.data[G.OFF_AT_KEY]["generation"] == 7
    for bad in (
        {"generation": "x"},
        {"generation": None},
        "junk",
        {"generation": True},
    ):
        cfg = RaceConfig(
            {
                G.ENABLED_KEY: True,
                G.OFF_AT_KEY: bad,
                G.GENERATION_DIR + "3": {"generation": 3},
            }
        )
        r = await G.init_scope_generation(cfg, log, {"SCOPE_FIELDS_ENABLED": "false"})
        print(
            "malformed offAt",
            repr(bad),
            "->",
            r,
            cfg.data[G.OFF_AT_KEY],
            cfg.data[G.ENABLED_KEY],
        )


# ---- guarded saves ----
async def test_guarded_saves() -> None:
    from app.config.configuration_service import ConfigConflict
    from app.connectors.api.router import _save_if_unchanged
    from app.migrations.guarded_save import save_if_unchanged

    cfg = RaceConfig({"p": {"a": 1}})
    assert await save_if_unchanged(cfg, "p", {"a": 1}, {"a": 2}) and cfg.data["p"] == {
        "a": 2
    }
    assert not await save_if_unchanged(cfg, "p", {"a": 1}, {"a": 3}) and cfg.data[
        "p"
    ] == {"a": 2}
    assert (
        not await save_if_unchanged(cfg, "absent", {"a": 1}, {"a": 3})
        and "absent" not in cfg.data
    )
    with pytest.raises(ConfigConflict):
        await _save_if_unchanged(cfg, "p", {"a": 1}, {"a": 9})
    assert cfg.data["p"] == {"a": 2}
    # first save of a never-configured connector: read None, stored None
    assert await _save_if_unchanged(cfg, "new", None, {"x": 1}) and cfg.data["new"] == {
        "x": 1
    }
    with pytest.raises(ConfigConflict):
        await _save_if_unchanged(cfg, "p2", None, {"x": 1}) if cfg.data.setdefault(
            "p2", {"y": 1}
        ) else None


# ---- allowlisted as "unconditional" but are lost-update shapes (a sample of the allowlist) ----
async def test_allowlisted_reschedule_resurrects_a_cleared_intent() -> None:
    from app.connectors.services.connector_intents import ConnectorIntentStore

    st = ConnectorIntentStore("/services/intents/", RuntimeError, "x")
    cfg = RaceConfig({})  # the cleanup finished and cleared the intent
    await st.reschedule(
        cfg, {"connectorId": "c1", "orgId": "o"}, next_attempt_at=5
    )
    assert "/services/intents/c1" not in cfg.data, (
        "a cleared intent was written back by a stale reschedule"
    )


async def test_allowlisted_manifest_write_loses_an_entry_recorded_by_another_process() -> None:
    import inspect

    from app.services.vector_db.collection_manifest import (
        CollectionManifestStore,
        ManagedCollection,
    )

    cfg = RaceConfig({})
    a, b = (
        CollectionManifestStore(cfg, logging.getLogger("q")),
        CollectionManifestStore(cfg, logging.getLogger("q")),
    )
    sig = inspect.signature(ManagedCollection)
    kw = {p: ("x" if p != "collection_type" else "t") for p in sig.parameters}
    e1 = ManagedCollection(**{**kw, "name": "c1"})
    e2 = ManagedCollection(**{**kw, "name": "c2"})
    # process B records c2 after A decided on the empty manifest and before A's write: A's change is made on what is stored then
    real = cfg.create_config_if_absent  # a new entry is created under its own key
    fired = []

    async def other_process_writes_first(key, value) -> bool:
        if not fired:
            fired.append(1)
            await b.record(e2)
        return await real(key, value)

    cfg.create_config_if_absent = other_process_writes_first
    await a.record(e1)
    prefix = "/services/vectordb/collection_manifest/"  # one key per collection
    names = sorted(k[len(prefix):] for k in cfg.data if k.startswith(prefix))
    print("manifest after the interleaving:", names)
    assert names == ["c1", "c2"], f"entry lost: {names}"
