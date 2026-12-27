"""A restart with the wrong SECRET_KEY over every route of the configuration routers, on a real Redis: every route
that reads a stored secret answers 503 (or 409), none writes, and after a restart with the right key every value is
intact. The platform settings are the exception: their feature flags answer their safe values, so a route that read
only them answers as it would with every flag stored at its safe value. Without Redis it fails when REDIS_IT_HOST is
set (CI) and is skipped otherwise (kv_backends.py; REDIS_IT_HOST / REDIS_IT_PORT, default localhost:6389).

  docker compose -f deployment/docker-compose/docker-compose.integration.kv.yml up -d --wait
  cd backend/python && pytest tests/integration/kv/test_wrong_key_restart.py -m integration
"""
from __future__ import annotations

import importlib
import json
import logging
import uuid

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore

from . import wrong_key_sweep as sweep
from .kv_backends import REDIS_HOST, REDIS_PORT, require

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="function"), pytest.mark.timeout(900)]

ROUTERS = (
    "app.connectors.api.router",
    "app.api.routes.toolsets",
    "app.api.routes.mcp_servers",
    "app.api.routes.api_toolsets",
    "app.api.routes.openai_models",
)


def _store(monkeypatch: pytest.MonkeyPatch, secret_key: str, prefix: str) -> tuple[ConfigurationService, EncryptedKeyValueStore]:
    monkeypatch.setenv("SECRET_KEY", secret_key)
    monkeypatch.setenv("PIPESHUB_HARDENED", "false")  # a key this short
    monkeypatch.setenv("KV_STORE_TYPE", "redis")
    monkeypatch.setenv("REDIS_HOST", REDIS_HOST)
    monkeypatch.setenv("REDIS_PORT", str(REDIS_PORT))
    monkeypatch.setenv("REDIS_KV_PREFIX", prefix)
    # One process plays three; the change-watch thread is not under test.
    monkeypatch.setattr(ConfigurationService, "_start_watch", lambda self: None)
    sweep.forget_process_singletons()
    kv = EncryptedKeyValueStore(sweep.log)
    return ConfigurationService(sweep.log, kv), kv


@pytest.mark.parametrize("backend", ["redis"])
async def test_a_wrong_key_restart_refuses_every_route_and_loses_nothing(
    monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    require(backend)
    modules = {name: importlib.import_module(name) for name in ROUTERS}
    run = uuid.uuid4().hex
    right, wrong = f"right-{run}", f"wrong-{run}"

    cs, kv = _store(monkeypatch, right, f"wrong-key-it:{run}:discover:")
    keys = await sweep.discover(cs, sweep.Recorder(kv), modules)
    await cs.close()
    assert len(keys) > 10, keys

    cs, kv = _store(monkeypatch, right, f"wrong-key-it:{run}:")
    digests = await sweep.seed(cs, kv, keys)
    await cs.close()

    cs, kv = _store(monkeypatch, wrong, f"wrong-key-it:{run}:")
    outcomes = await sweep.sweep(cs, sweep.Recorder(kv), modules, set(keys))
    changed = await sweep.changed_keys(kv, digests)
    await cs.close()
    failures = [o for o in sweep.as_dicts(outcomes) if o["verdict"] == "fail"]
    assert failures == [], json.dumps(failures, indent=1)
    assert sum(o.verdict == "pass" for o in outcomes) > 20
    assert changed == []

    cs, kv = _store(monkeypatch, right, f"wrong-key-it:{run}:")
    assert await sweep.changed_keys(kv, digests) == []
    assert await sweep.unreadable_with_right_key(cs, keys) == []
    differ = await sweep.unlike_safe_flags(cs, modules, outcomes)
    await cs.close()
    assert differ == [], json.dumps(differ, indent=1)
    logging.getLogger(__name__).info("refused %d of %d calls", sum(o.verdict == "pass" for o in outcomes), len(outcomes))
