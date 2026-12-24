"""The catalog keeps a scope as bounded pages in the config store and rewrites only what changed."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest

from app.modules.record_index.catalog import AttributeDefinition, AttributeType
from app.modules.record_index.stores import (
    CATALOG_PAGE_MAX_STORED_BYTES,
    CATALOG_PAGE_SIZE,
    CATALOG_ROOT,
    ConfigCatalogStore,
    StoreWriteFailed,
    stored_page_bytes,
)
from tests.support.config_double import bridge_cas_class


class _Config:
    """Lists a directory by its prefix, as the config store does for a key ending in "/"."""

    def __init__(self, *, deletes: bool = True) -> None:
        self.data: dict[str, Any] = {}
        self.writes: list[str] = []
        self.deletes = deletes

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return [k for k in self.data if k.startswith(directory)]

    async def get_config(self, key: str, default: Any = None, use_cache: bool = False,  # noqa: ANN401
                         *, raise_on_error: bool = False, keep_in_cache: bool = True) -> Any:  # noqa: ANN401
        return self.data.get(key, default)

    async def set_config(self, key: str, value: Any) -> bool:  # noqa: ANN401
        self.writes.append(key)
        self.data[key] = value
        return True

    async def delete_config(self, key: str) -> bool:
        if not self.deletes:
            return False
        return self.data.pop(key, None) is not None


bridge_cas_class(_Config)


def _defs(connector: str, count: int) -> list[AttributeDefinition]:
    return [AttributeDefinition(key=f"{connector}/customfield_{n:05d}", label=f"Field {n}", type=AttributeType.NUMBER,
                                connector_name="JIRA", connector_id=connector) for n in range(count)]


def _save(config: _Config, scope: str, definitions: list[AttributeDefinition]) -> None:
    asyncio.run(ConfigCatalogStore(config).save_scope("org", scope, definitions))  # type: ignore[arg-type]


def _load(config: _Config) -> list[AttributeDefinition]:
    return asyncio.run(ConfigCatalogStore(config).load("org"))  # type: ignore[arg-type]


def test_a_large_scope_is_stored_as_bounded_pages_and_loads_whole() -> None:
    config = _Config()
    _save(config, "jira-1", _defs("jira-1", 2 * CATALOG_PAGE_SIZE + 1))
    pages = sorted(config.data)
    assert pages == [f"{CATALOG_ROOT}/org/jira-1/{n:05d}" for n in range(3)]
    assert max(len(config.data[k]) for k in pages) == CATALOG_PAGE_SIZE
    assert len(_load(config)) == 2 * CATALOG_PAGE_SIZE + 1


def test_a_page_of_non_ascii_definitions_is_split_by_its_stored_bytes_not_only_its_row_count() -> None:
    config = _Config()
    wide = [replace(d, label="項目" * 128, description="説明文" * 400) for d in _defs("jira-1", CATALOG_PAGE_SIZE)]
    _save(config, "jira-1", wide)
    pages = sorted(config.data)
    assert len(pages) > 1
    assert all(stored_page_bytes(config.data[k]) <= CATALOG_PAGE_MAX_STORED_BYTES for k in pages)
    assert len(_load(config)) == CATALOG_PAGE_SIZE


def test_a_scope_that_did_not_change_writes_nothing() -> None:
    config = _Config()
    definitions = _defs("jira-1", CATALOG_PAGE_SIZE + 10)
    _save(config, "jira-1", definitions)
    config.writes.clear()
    _save(config, "jira-1", list(reversed(definitions)))
    assert config.writes == []


def test_only_the_page_that_changed_is_written() -> None:
    config = _Config()
    definitions = _defs("jira-1", CATALOG_PAGE_SIZE + 10)
    _save(config, "jira-1", definitions)
    config.writes.clear()
    _save(config, "jira-1", [*definitions[:-1], replace(definitions[-1], label="Renamed")])
    assert config.writes == [f"{CATALOG_ROOT}/org/jira-1/00001"]


def test_a_scope_that_shrank_drops_its_old_pages_and_an_emptied_one_holds_none() -> None:
    config = _Config()
    _save(config, "jira-1", _defs("jira-1", 2 * CATALOG_PAGE_SIZE + 1))
    _save(config, "jira-1", _defs("jira-1", 10))
    assert sorted(config.data) == [f"{CATALOG_ROOT}/org/jira-1/00000"]
    assert len(_load(config)) == 10
    _save(config, "jira-1", [])
    assert config.data == {}


def test_a_scope_never_touches_another_whose_name_starts_alike() -> None:
    config = _Config()
    _save(config, "jira-10", _defs("jira-10", 3))
    _save(config, "jira-1", [])
    assert sorted(config.data) == [f"{CATALOG_ROOT}/org/jira-10/00000"]


def test_an_old_page_the_store_would_not_delete_raises() -> None:
    config = _Config(deletes=False)
    _save(config, "jira-1", _defs("jira-1", CATALOG_PAGE_SIZE + 1))
    with pytest.raises(StoreWriteFailed):
        _save(config, "jira-1", _defs("jira-1", 1))
