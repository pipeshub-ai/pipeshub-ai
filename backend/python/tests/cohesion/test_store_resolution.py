"""The Python services make of a store setting what ``contracts/deployment/store-settings.json`` says they do.

The store record (Node) is tested against the same cases, so that it cannot accept a value the services read otherwise.
"""

from __future__ import annotations

import json
import secrets
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agents.agent_loop.cancellation import factory as cancellation_factory
from app.config.providers import encrypted_store
from app.services.graph_db import graph_db_provider_factory as graph_factory
from app.services.vector_db import vector_db_provider_factory as vector_factory
from app.utils.encryption.encryption_service import EncryptionService
from tests.cohesion.support import REPO_ROOT

RESOLUTION = json.loads((REPO_ROOT / "contracts" / "deployment" / "store-settings.json").read_text(encoding="utf-8"))[
    "resolution"
]


def _cases(setting: str) -> list[Any]:
    return [pytest.param(value, store, id=repr(value)) for value, store in RESOLUTION[setting]]


def _set(monkeypatch: pytest.MonkeyPatch, setting: str, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv(setting, raising=False)
    else:
        monkeypatch.setenv(setting, value)


@pytest.mark.parametrize(("value", "store"), _cases("KV_STORE_TYPE"))
def test_the_key_value_store(value: str | None, store: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, "KV_STORE_TYPE", value)
    monkeypatch.setenv("SECRET_KEY", secrets.token_hex(32))
    opened: list[str] = []
    cls = encrypted_store.EncryptedKeyValueStore
    monkeypatch.setattr(cls, "_create_redis_store", lambda *_: opened.append("redis"))
    monkeypatch.setattr(cls, "_create_etcd_store", lambda *_: opened.append("etcd"))
    monkeypatch.setattr(
        encrypted_store.KeyValueStoreFactory, "create_store", lambda **_: opened.append("postgres"),
    )
    # the store takes the process's cipher, which this test's key and logger must not become
    monkeypatch.setattr(EncryptionService, "_instance", None)
    cls(MagicMock())
    assert opened == [store]


@pytest.mark.parametrize(("value", "store"), _cases("KV_STORE_TYPE"))
def test_the_cancel_signals_store(value: str | None, store: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, "KV_STORE_TYPE", value)
    opened: list[str] = []
    monkeypatch.setattr(
        cancellation_factory.KeyValueStoreFactory,
        "create_store",
        lambda *, store_type, **_: opened.append(store_type.name.lower().removesuffix("3")),
    )
    monkeypatch.setattr(cancellation_factory, "etcd_store_config", lambda: object())
    cancellation_factory._build_kv_store()
    assert opened == [store]


@pytest.mark.parametrize(("value", "store"), _cases("DATA_STORE"))
async def test_the_graph_store(value: str | None, store: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, "DATA_STORE", value)
    monkeypatch.setattr(graph_factory, "check_profile_graph_store", AsyncMock())
    monkeypatch.setattr(graph_factory, "announce_store_calls", lambda provider, _: provider)
    factory = graph_factory.GraphDBProviderFactory
    monkeypatch.setattr(factory, "_create_arango_http_provider", AsyncMock(return_value="arangodb"))
    monkeypatch.setattr(factory, "_create_neo4j_provider", AsyncMock(return_value="neo4j"))
    # the PostgreSQL branch is inline: it starts by checking the runtime's settings
    monkeypatch.setattr("app.edition.check_runtime_settings", MagicMock(side_effect=_Opened("postgres")))
    try:
        opened = await factory.create_provider(MagicMock(), MagicMock())
    except _Opened as reached:
        opened = str(reached)
    except ValueError:
        opened = None
    assert opened == store


class _Opened(Exception):
    pass


@pytest.mark.parametrize(("value", "store"), _cases("VECTOR_DB_TYPE"))
async def test_the_vector_store(value: str | None, store: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, "VECTOR_DB_TYPE", value)
    monkeypatch.setattr(vector_factory, "announce_store_calls", lambda provider, _: provider)
    monkeypatch.setattr(vector_factory, "govern_vector_traffic", lambda provider, _: provider)
    factory = vector_factory.VectorDBProviderFactory
    for name in ("qdrant", "opensearch", "redis", "pgvector"):
        monkeypatch.setattr(factory, f"_create_{name}", AsyncMock(return_value=name))
    try:
        opened = await factory.create_provider(MagicMock(), MagicMock())
    except ValueError:
        opened = None
    assert opened == store
