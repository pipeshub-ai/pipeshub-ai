"""A restart with the wrong SECRET_KEY, replayed over every route of the given FastAPI routers.

discover (right key, empty scratch prefix): every route is called once per request body; the secret-bearing keys it
    reads are recorded.
seed (right key): each recorded key is created encrypted under the live prefix; its stored bytes are digested.
wrong (another key): every route is called again with the same arguments. A route that read a seeded key must raise
    SecretUnavailable / ConfigConflict (503 / 409), except the platform settings: feature flags read there answer their
    registry safe value. No route may write or delete a seeded key; every seeded key keeps its bytes.
verify (right key): every seeded key still holds the seeded bytes and decrypts to the seeded value. A route that read
    only the platform settings answers as it does with every flag stored at its safe value.

Used in one process by test_wrong_key_restart.py, and as three processes by the operator replay.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import typing
from dataclasses import asdict, dataclass, field
from unittest.mock import AsyncMock, MagicMock

from fastapi import HTTPException, Request
from fastapi.routing import APIRoute
from starlette.responses import Response

from app.config.configuration_service import ConfigConflict, ConfigurationService
from app.config.secret_keys import is_secret_bearing
from app.services.featureflag.platform_settings import (
    PLATFORM_SETTINGS_KEY,
    feature_flag_safe_values,
    flag_safe_value,
)
from app.utils.encryption.encryption_service import EncryptionService, SecretUnavailable

if typing.TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.config.providers.encrypted_store import EncryptedKeyValueStore

log = logging.getLogger("wrong-key-sweep")
ORG = "64b7f0c2a1b2c3d4e5f60718"
USER = "64b7f0c2a1b2c3d4e5f60719"

BODIES: dict[str, dict] = {
    "empty": {},
    "app": {
        "oauthInstanceName": "Sweep", "connectorScope": "team", "instanceName": "Sweep", "authType": "OAUTH",
        "config": {"clientId": "c", "clientSecret": "s"}, "auth": {"clientId": "c", "clientSecret": "s"},
        "oauthConfigId": "x1", "name": "Sweep", "url": "https://mcp.example.com", "toolsetType": "jira",
    },
}
# Read in safe mode by design: an unreadable flag answers its registry safe value, not a refusal.
SAFE_MODE_KEYS = frozenset({PLATFORM_SETTINGS_KEY})
READ_METHODS = ("get_key", "get_raw", "get_for_update")
WRITE_METHODS = ("create_key", "update_value", "compare_and_set", "delete_key")


@dataclass
class Outcome:
    route: str
    body: str
    read_seeded: list[str] = field(default_factory=list)
    wrote_seeded: list[str] = field(default_factory=list)
    status: int | None = None
    code: str | None = None
    verdict: str = "not-reached"  # fail, pass (refused), safe (read only the settings, in safe mode), not-reached
    detail: str = ""


def forget_process_singletons() -> None:
    """A "restart" for the in-process test: the next store builds its cipher from SECRET_KEY again."""
    EncryptionService._instance = None


class Recorder:
    """Wraps a live EncryptedKeyValueStore: which keys a call read, and which it changed."""

    def __init__(self, kv: EncryptedKeyValueStore) -> None:
        self.reads: set[str] = set()
        self.writes: set[str] = set()
        for name in READ_METHODS + WRITE_METHODS:
            real = getattr(kv, name)

            def wrap(
                real: Callable[..., Awaitable[object]] = real, name: str = name
            ) -> Callable[..., Awaitable[object]]:
                async def call(key: str, *args: object, **kwargs: object) -> object:
                    if name in READ_METHODS:
                        self.reads.add(key)
                    result = await real(key, *args, **kwargs)
                    if name in WRITE_METHODS and (name != "compare_and_set" or result):
                        self.writes.add(key)
                    return result
                return call
            setattr(kv, name, wrap())

    def reset(self) -> None:
        self.reads.clear()
        self.writes.clear()


def _request(body: dict, cs: ConfigurationService) -> MagicMock:
    req = MagicMock(spec=Request)
    req.state.user = {"userId": USER, "orgId": ORG, "role": "admin", "isAdmin": True}
    req.headers = {"authorization": "Bearer sweep"}
    req.query_params = {}
    req.path_params = {}
    req.json = AsyncMock(return_value=dict(body))
    req.body = AsyncMock(return_value=b"{}")
    container = MagicMock()
    container.config_service.return_value = cs
    container.logger.return_value = log
    req.app.container = container
    req.app.state.config_service = cs
    req.app.state.connector_registry = MagicMock(_connectors={})
    req.base_url = "http://127.0.0.1:9/"
    req.url = MagicMock(path="/sweep")
    return req


def _value_for(name: str, param: inspect.Parameter, hints: dict, body: dict, cs: ConfigurationService) -> object:
    ann = hints.get(name, param.annotation)
    if ann is Request or name == "request":
        return _request(body, cs)
    if name == "config_service" or ann is ConfigurationService:
        return cs
    default = param.default
    real_default = getattr(default, "default", default)
    is_dependency = callable(getattr(default, "dependency", None))
    has_value = real_default is not ... and not repr(real_default).startswith("PydanticUndefined")
    if default is not inspect.Parameter.empty and not is_dependency and has_value:
        return real_default
    if ann is str or ann == typing.Optional[str]:
        if "type" in name:
            return "jira"
        return "x1"
    if ann is int:
        return 1
    if ann is bool:
        return False
    if hasattr(ann, "model_construct"):
        try:
            return ann.model_construct(**body)
        except Exception:
            return ann.model_construct()
    return AsyncMock()


def routes_of(modules: dict[str, object]) -> list[tuple[str, APIRoute]]:
    out: list[tuple[str, APIRoute]] = []
    for module_name, module in modules.items():
        routes = getattr(getattr(module, "router", None), "routes", [])
        out.extend((f"{module_name} {sorted(r.methods)[0]} {r.path}", r) for r in routes if isinstance(r, APIRoute))
    return out


async def _call(route: APIRoute, body: dict, cs: ConfigurationService) -> tuple[int | None, str | None, str]:
    fn = route.endpoint
    hints = typing.get_type_hints(fn) if hasattr(fn, "__annotations__") else {}
    kwargs = {n: _value_for(n, p, hints, body, cs) for n, p in inspect.signature(fn).parameters.items()}
    try:
        result = await asyncio.wait_for(fn(**kwargs), timeout=10)
    except SecretUnavailable as e:
        return 503, "CONFIG_UNREADABLE", e.reason or ""
    except ConfigConflict:
        return 409, "CONFIG_CONFLICT", ""
    except HTTPException as e:
        detail = e.detail if isinstance(e.detail, dict) else {}
        return e.status_code, detail.get("code"), str(e.detail)[:120]
    except Exception as e:
        return 500, type(e).__name__, str(e)[:120]
    if isinstance(result, Response):
        return result.status_code, None, bytes(getattr(result, "body", b"") or b"")[:120].decode(errors="replace")
    return 200, None, str(result)[:120]


async def discover(cs: ConfigurationService, rec: Recorder, modules: dict[str, object]) -> list[str]:
    keys: set[str] = set()
    for _, route in routes_of(modules):
        for body in BODIES.values():
            rec.reset()
            await _call(route, body, cs)
            keys |= {k for k in rec.reads if is_secret_bearing(k)}
    return sorted(keys)


def _digest(raw: bytes | None) -> str:
    return hashlib.sha256(raw if raw is not None else b"<absent>").hexdigest()


async def seed(cs: ConfigurationService, kv: EncryptedKeyValueStore, keys: list[str]) -> dict[str, str]:
    digests = {}
    for key in keys:
        await kv.store.delete_key(key)
        if not await cs.create_config_if_absent(key, {"seededBy": "wrong-key-restart", "key": key}):
            raise RuntimeError(f"seed {key}: lost a race")
        digests[key] = _digest(await kv.store.get_raw(key))
    return digests


async def sweep(cs: ConfigurationService, rec: Recorder, modules: dict[str, object], seeded: set[str]) -> list[Outcome]:
    outcomes = []
    for name, route in routes_of(modules):
        for body_name, body in BODIES.items():
            rec.reset()
            status, code, detail = await _call(route, body, cs)
            o = Outcome(name, body_name, sorted(rec.reads & seeded), sorted(rec.writes & seeded), status, code, detail=detail)
            refused = (status, code) in ((503, "CONFIG_UNREADABLE"), (409, "CONFIG_CONFLICT"))
            must_refuse = set(o.read_seeded) - SAFE_MODE_KEYS
            if o.wrote_seeded or (must_refuse and not refused):
                o.verdict = "fail"
            elif o.read_seeded:
                o.verdict = "pass" if refused else "safe"
            outcomes.append(o)
    return outcomes


async def unlike_safe_flags(cs: ConfigurationService, modules: dict[str, object], outcomes: list[Outcome]) -> list[dict]:
    """Calls each route that read only the platform settings and was not refused again, with every flag stored at its
    registry safe value; returns those that answer differently. A "refuse" flag would have been a 503, so it is left out."""
    flags = {name: safe for name in feature_flag_safe_values() if isinstance(safe := flag_safe_value(name), bool)}
    assert await cs.update_config(PLATFORM_SETTINGS_KEY, lambda _current: {"featureFlags": flags})
    routes = dict(routes_of(modules))
    differ = []
    for o in outcomes:
        if o.verdict == "safe":
            status, code, detail = await _call(routes[o.route], BODIES[o.body], cs)
            if (status, code) != (o.status, o.code):
                differ.append({**asdict(o), "with_safe_flags": [status, code, detail]})
    return differ


async def changed_keys(kv: EncryptedKeyValueStore, digests: dict[str, str]) -> list[str]:
    return [k for k, want in digests.items() if _digest(await kv.store.get_raw(k)) != want]


async def unreadable_with_right_key(cs: ConfigurationService, keys: list[str]) -> list[str]:
    bad = []
    for key in keys:
        try:
            value = await cs.get_config(key, use_cache=False)
            if not isinstance(value, dict) or value.get("key") != key:
                bad.append(key)
        except SecretUnavailable:
            bad.append(key)
    return bad


def as_dicts(outcomes: list[Outcome]) -> list[dict]:
    return [asdict(o) for o in outcomes]
