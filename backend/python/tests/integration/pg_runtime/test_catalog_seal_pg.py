"""The attribute catalog's v1 seal (tests/support/catalog_seal_cases.py) on the PostgreSQL store, as the connectors role
that saves the catalog, on a migrated database (pg-runtime.yml runs it with key-value access enforced and not). Redis and
etcd run the same cases in tests/integration/kv/test_catalog_seal_it.py."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from tests.support.catalog_seal_cases import CASES

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

log = logging.getLogger("catalog-seal-pg")


@pytest.fixture
async def config(monkeypatch: pytest.MonkeyPatch, runtime) -> AsyncIterator[ConfigurationService]:
    monkeypatch.setenv("KV_STORE_TYPE", "postgres")
    monkeypatch.setenv("PG_LISTEN_URL", runtime.cfg.dsn)
    service = ConfigurationService(log, EncryptedKeyValueStore(log))
    yield service
    await service.close()


@pytest.mark.parametrize("case", sorted(CASES))
async def test_the_v1_seal(config: ConfigurationService, case: str, uid: str) -> None:
    await CASES[case](config, f"seal-pg-{uid}")
