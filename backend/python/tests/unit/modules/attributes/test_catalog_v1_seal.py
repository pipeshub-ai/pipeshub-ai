"""The catalog writes no v1 page and seals each scope's v1 directory; a v1-only build's write after that is read as a
rollback and healed by the next save. The cases in ``tests/support/catalog_seal_cases.py`` run here on a real
``ConfigurationService`` over the in-memory store; the Redis, etcd and PostgreSQL runs are integration tests."""

from __future__ import annotations

import hashlib
import logging
import uuid
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.modules.attributes import catalog_store as cs
from app.modules.attributes.catalog_store import (
    V1_FIRST_COMMIT,
    V1_LAST_WRITER,
    CatalogRolledBack,
    CatalogUnreadable,
    GenerationalCatalogStore,
)
from app.modules.record_index import lookup
from app.utils.encryption.encryption_service import EncryptionService
from tests.support.catalog_seal_cases import (
    CASES,
    SCOPE,
    defs,
    frozen_defs,
    pointer_key,
    v1_build,
)
from tests.unit.modules.attributes.fixtures import v1_store_c2c731c5 as frozen

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

log = logging.getLogger("catalog-v1-seal")
FIXTURE = Path(frozen.__file__)
#: The frozen v1 code's hash. A change to the fixture is a change to what the seal is proved against: never edit it.
FIXTURE_SHA256 = "bdebc5386ea43543aaf29cd659f2a76ef3adf8ce282c75cf10cf777ed4d2b4ac"


def _service(inner: InMemoryKeyValueStore) -> ConfigurationService:
    secret = "catalog-seal-key"
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(secret.encode()).hexdigest(), log)
    kv.store = inner
    with patch.dict("os.environ", {"SECRET_KEY": secret, "PIPESHUB_HARDENED": "false"}), \
            patch.object(ConfigurationService, "_start_watch"):
        return ConfigurationService(log, kv)


@pytest.fixture
async def config() -> AsyncIterator[ConfigurationService]:
    service = _service(InMemoryKeyValueStore(log))
    yield service
    await service.close()


@pytest.mark.parametrize("case", sorted(CASES))
async def test_the_v1_seal_on_the_in_memory_store(config: ConfigurationService, case: str) -> None:
    await CASES[case](config, f"org-{uuid.uuid4().hex[:8]}")


def test_the_frozen_v1_code_is_unchanged() -> None:
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == FIXTURE_SHA256
    assert frozen.FROZEN_AT.startswith(V1_FIRST_COMMIT)
    assert V1_LAST_WRITER and V1_LAST_WRITER != V1_FIRST_COMMIT


def test_a_rollback_is_an_unreadable_catalog() -> None:
    assert issubclass(CatalogRolledBack, CatalogUnreadable)


_NOT_READ = "Attributes of Jira could not be read; a name not found here may still be one of them."


async def test_a_rolled_back_scope_is_named_as_not_read_never_as_no_such_attribute(
    config: ConfigurationService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lookup, "_caches", {})
    await GenerationalCatalogStore(config).save_scope("org", SCOPE, defs("points", label="Story"))
    await v1_build(config).save_scope("org", SCOPE, frozen_defs("points"))
    lines = await lookup.describe_attributes(config, "org", [SCOPE], ["story points"], {SCOPE: "Jira"})
    assert lines[0] == _NOT_READ
    assert 'No attribute named like "story points" in the sources that could be read.' in lines
    assert not [line for line in lines if line.startswith("- ") or "sources you can open" in line]


async def test_a_warm_describe_cache_sees_a_rollback_within_its_ttl(
    config: ConfigurationService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bounded staleness docs/record-index.md ("Rollback") states: a catalog a process loaded before the v1 write
    is answered from until ``CATALOG_CACHE_SECONDS`` pass, as for any catalog change; then the scope is named as not read."""
    from app.modules.record_index import catalog as catalog_module

    now = [1_000.0]
    monkeypatch.setattr(catalog_module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(lookup, "_caches", {})
    await GenerationalCatalogStore(config).save_scope("org", SCOPE, defs("points", label="Story"))
    warm = await lookup.describe_attributes(config, "org", [SCOPE], ["story points"], {})
    assert warm != [lookup.LOOKUP_UNAVAILABLE]
    await v1_build(config).save_scope("org", SCOPE, frozen_defs("points"))

    assert await lookup.describe_attributes(config, "org", [SCOPE], ["story points"], {}) == warm
    now[0] += catalog_module.CATALOG_CACHE_SECONDS
    assert _NOT_READ in await lookup.describe_attributes(config, "org", [SCOPE], ["story points"], {SCOPE: "Jira"})

async def test_a_pointer_with_a_leftover_closing_list_reads_and_one_with_a_foreign_seal_token_does_not(
    config: ConfigurationService,
) -> None:
    store = GenerationalCatalogStore(config)
    await store.save_scope("org", SCOPE, defs("a"))
    pointer = await config.get_config(pointer_key("org"), use_cache=False)
    for closing in (["*"], [f"{SCOPE}/a"]):
        left = {**pointer, "closing": closing}
        assert await config.compare_and_set_config(pointer_key("org"), pointer, left)
        assert [d.key for d in await GenerationalCatalogStore(config).load_scope("org", SCOPE)] == [f"{SCOPE}/a"]
        assert await config.compare_and_set_config(pointer_key("org"), left, pointer)

    await store.save_scope("org", SCOPE, defs("a", "b"))
    pointer = await config.get_config(pointer_key("org"), use_cache=False)
    assert await config.compare_and_set_config(pointer_key("org"), pointer, {**pointer, "closing": ["x"]})
    await store.save_scope("org", SCOPE, defs("a"))
    assert "closing" not in await config.get_config(pointer_key("org"), use_cache=False)

    pointer = await config.get_config(pointer_key("org"), use_cache=False)
    assert await config.compare_and_set_config(pointer_key("org"), pointer, {**pointer, "v1_sealed": "yes"})
    with pytest.raises(CatalogRolledBack):
        await GenerationalCatalogStore(config).load_scope("org", SCOPE)


def test_no_v1_write_path_is_left() -> None:
    for name in ("_mark_closing", "_narrow_v1", "_widen_v1"):
        assert not hasattr(GenerationalCatalogStore, name)
    assert not hasattr(cs, "CATALOG_CLOSING_MAX_STORED_BYTES")
    with pytest.raises(TypeError):
        GenerationalCatalogStore(object(), write_v1=True)  # type: ignore[arg-type,call-arg]
