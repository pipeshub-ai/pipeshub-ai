"""The catalog reads the keys a listing gives it under the directory it asked for: with the organization's id ahead
of them or without, never in another form. And a generation whose pages are gone can be declared over or removed."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.connectors.sources.custom_source import contract
from app.connectors.sources.custom_source.attributes import Schemas
from app.connectors.sources.custom_source.removal import forget_schema
from app.modules.attributes.catalog_store import (
    V2_ROOT,
    CatalogPagesMissing,
    CatalogUnreadable,
    GenerationalCatalogStore,
)
from tests.support.catalog_seal_cases import SCOPE, defs
from tests.unit.modules.attributes.test_catalog_v1_seal import _service, log

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.config.configuration_service import ConfigurationService


@pytest.fixture
async def config() -> AsyncIterator[ConfigurationService]:
    service = _service(InMemoryKeyValueStore(log))
    yield service
    await service.close()


class _ListedAs:
    """A service whose listings name each key with ``ahead`` in front, and that records what is deleted."""

    def __init__(self, inner: ConfigurationService, ahead: str) -> None:
        self._inner, self._ahead, self.deleted = inner, ahead, []

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._inner, name)

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return [self._ahead + key for key in await self._inner.list_keys_in_directory(directory)]

    async def delete_config(self, key: str) -> bool:
        self.deleted.append(key)
        return await self._inner.delete_config(key)


async def _pages(config: ConfigurationService, org: str, scope: str) -> list[str]:
    return await config.list_keys_in_directory(f"{V2_ROOT}/{org}/{scope}/g/")


@pytest.mark.parametrize("ahead", ["another", "org-", "xx"])
async def test_a_key_listed_in_another_form_is_never_read_or_deleted(
    config: ConfigurationService, ahead: str,
) -> None:
    await GenerationalCatalogStore(config).save_scope("org", SCOPE, defs("a"))
    pages = await _pages(config, "org", SCOPE)
    listed = _ListedAs(config, ahead)
    store = GenerationalCatalogStore(listed, clock=lambda: 2**33)  # every generation is past its grace
    with pytest.raises(CatalogUnreadable):
        await store.load("org")
    with pytest.raises(CatalogUnreadable):
        await store.collect("org", SCOPE)
    assert listed.deleted == []
    assert await _pages(config, "org", SCOPE) == pages


def _property(name: str) -> contract.SchemaProperty:
    return contract.SchemaProperty(name=name, type="STRING", displayLabel=name.title(), filterable=True)


async def _lose_the_pages(config: ConfigurationService, org: str, source: str) -> None:
    for key in await _pages(config, org, source):
        await config.delete_config(key)


async def test_declaring_again_heals_a_source_whose_pages_are_gone(config: ConfigurationService) -> None:
    org, source = f"org{uuid.uuid4().hex[:8]}", str(uuid.uuid4())
    await Schemas(config).declare(org, source, [_property("region")])
    before = {d.key: d.key_epoch for d in await GenerationalCatalogStore(config).load_scope(org, source)}
    await _lose_the_pages(config, org, source)
    with pytest.raises(CatalogPagesMissing):
        await GenerationalCatalogStore(config).load(org)
    # A save that did not ask to rebuild still refuses, so a sync never restarts a source's epochs.
    with pytest.raises(CatalogPagesMissing):
        await GenerationalCatalogStore(config).save_scope(org, source, [])

    await Schemas(config).declare(org, source, [_property("region")])

    after = {d.key: d.key_epoch for d in await GenerationalCatalogStore(config).load(org)}
    assert after.keys() == before.keys()
    assert all(after[key] > before[key] for key in before)


async def test_a_source_whose_pages_are_gone_can_be_removed(config: ConfigurationService) -> None:
    org, source = f"org{uuid.uuid4().hex[:8]}", str(uuid.uuid4())
    await Schemas(config).declare(org, source, [_property("region")])
    await _lose_the_pages(config, org, source)

    await forget_schema(config, org, source)

    assert await config.list_keys_in_directory(f"{V2_ROOT}/{org}/{source}/") == []
    assert await GenerationalCatalogStore(config).load(org) == []
