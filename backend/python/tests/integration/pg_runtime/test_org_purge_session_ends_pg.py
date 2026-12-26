"""The org purge's key-value step on a real PostgreSQL, key-value access by prefix enforced (the default since platform_0014),
each service on its own login.

The session ends of an org (``/services/platform/sessionEnded/<org>/…``) are written by the Node API and only read here: the
connectors login may not delete them, so a purge that tried failed every pass and never finished. The purge leaves them to
the Node API's org erase, which deletes them with its own login before its final check.

Logins from ``scripts/prepare_pg_test_db.sh`` (``PG_CORE_URL`` connectors, ``PG_NODE_URL`` the Node API)."""

from __future__ import annotations

import logging
import os
import secrets

import pytest

from app.api.middlewares.auth import SESSION_ENDED_PREFIX
from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.services.principal_lifecycle.org_purge import delete_org_global_keys

URLS = {"connectors": os.getenv("PG_CORE_URL", ""), "node": os.getenv("PG_NODE_URL", "")}


def _service(monkeypatch, role: str) -> ConfigurationService:
    """The configuration service as ``role``'s process builds it; its store resolves its login on first use."""
    if not URLS[role]:
        pytest.fail(f"no PostgreSQL login for {role}: run scripts/prepare_pg_test_db.sh")
    monkeypatch.setenv("KV_STORE_TYPE", "postgres")
    monkeypatch.setenv("PG_CORE_URL", URLS[role])
    monkeypatch.setenv("PG_LISTEN_URL", URLS[role])
    monkeypatch.setenv("PG_POOLER", "none")
    monkeypatch.setenv("PG_RUNTIME_SERVICE", role)
    log = logging.getLogger(f"org-purge-{role}")
    return ConfigurationService(log, EncryptedKeyValueStore(log))


async def _started(svc: ConfigurationService) -> ConfigurationService:
    await svc.get_config("/services/endpoints", default=None)  # resolves the login while the environment is this role's
    return svc


async def test_the_purge_leaves_the_session_ends_to_the_node_api_which_deletes_them(monkeypatch) -> None:
    org, other = secrets.token_hex(12), secrets.token_hex(12)
    keys = [f"{SESSION_ENDED_PREFIX}{org}/_org", f"{SESSION_ENDED_PREFIX}{org}/u1"]
    node = await _started(_service(monkeypatch, "node"))
    try:
        for key in (*keys, f"{SESSION_ENDED_PREFIX}{other}/_org"):
            assert await node.set_config(key, {"at": 1, "type": "ORG REMOVED"})
    finally:
        await node.close()

    conn = await _started(_service(monkeypatch, "connectors"))
    try:
        # The connectors login may not delete them: this raised ConfigKeyNotDeletedError, so every pass failed.
        await delete_org_global_keys(conn, org)
    finally:
        await conn.close()

    node = await _started(_service(monkeypatch, "node"))
    try:
        assert sorted(await node.list_keys_in_directory(f"{SESSION_ENDED_PREFIX}{org}/")) == sorted(keys)
        # the Node API's org erase (sweepSessionEnds) on its own login
        for key in await node.list_keys_in_directory(f"{SESSION_ENDED_PREFIX}{org}/"):
            assert await node.delete_config(key)
        assert await node.list_keys_in_directory(f"{SESSION_ENDED_PREFIX}{org}/") == []
        assert await node.list_keys_in_directory(f"{SESSION_ENDED_PREFIX}{other}/") == [f"{SESSION_ENDED_PREFIX}{other}/_org"]
        await node.delete_config(f"{SESSION_ENDED_PREFIX}{other}/_org")
    finally:
        await node.close()
