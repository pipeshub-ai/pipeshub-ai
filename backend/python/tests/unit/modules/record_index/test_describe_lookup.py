"""``find_records`` ``describe`` looks up a name that is not a declared field in the attribute catalog."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import ValidationError

from app.agents.actions.knowledge_graph.ops.record_query import render
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.record_index import lookup
from app.modules.record_index.catalog import (
    AttributeDefinition,
    AttributeType,
    Visibility,
    definitions_to_rows,
)
from app.modules.record_index.stores import CATALOG_ROOT, StoreWriteFailed
from app.modules.retrieval.record_query.model import RecordQuery, RecordQueryResult
from tests.support.catalog_seal_cases import v1_build
from tests.support.config_double import bridge_cas_class
from tests.support.embedding_config import config_service
from tests.unit.modules.attributes.fixtures import v1_store_c2c731c5 as frozen


class _Config:
    """As the config store lists keys: a directory (ending in "/") by its prefix scan, a bare prefix by reading
    every key it holds (``EncryptedKeyValueStore.list_keys_in_directory``)."""

    def __init__(self, data: dict[str, Any] | None = None, *, saves: bool = True, fails: bool = False,
                 reads_fail: bool = False) -> None:
        self.data = dict(data or {})
        self.saves, self.fails, self.reads_fail = saves, fails, reads_fail
        self.full_scans = 0
        self.listings = 0

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        if self.fails:
            raise ConnectionError("store down")
        self.listings += 1
        await asyncio.sleep(0)  # a store answers later: lookups that missed together are all waiting
        if not directory.endswith("/"):
            self.full_scans += 1
        return [k for k in self.data if k.startswith(directory)]

    async def get_config(self, key: str, default: Any = None, use_cache: bool = False,  # noqa: ANN401
                         *, raise_on_error: bool = False) -> Any:  # noqa: ANN401
        if self.reads_fail:
            if raise_on_error:
                raise ConnectionError("store down")
            return default
        return self.data.get(key, default)

    async def set_config(self, key: str, value: Any) -> bool:  # noqa: ANN401
        if self.saves:
            self.data[key] = value
        return self.saves

    async def delete_config(self, key: str) -> bool:
        return self.data.pop(key, None) is not None


bridge_cas_class(_Config)


def _defn(connector: str, fid: str, label: str, **kw: Any) -> AttributeDefinition:  # noqa: ANN401
    return AttributeDefinition(key=f"{connector}/{fid}", label=label, type=AttributeType.NUMBER,
                               connector_name="JIRA", connector_id=connector, **kw)


def _config() -> _Config:
    return _Config({
        f"{CATALOG_ROOT}/org/jira-1/00000": definitions_to_rows([_defn("jira-1", "c1", "Story points")]),
        f"{CATALOG_ROOT}/org/jira-2/00000": definitions_to_rows([_defn("jira-2", "c1", "Story points")]),
        f"{CATALOG_ROOT}/org/hr-1/00000": definitions_to_rows([_defn("hr-1", "c9", "Salary band"),
                                                         _defn("hr-1", "c8", "Bonus", visibility=Visibility.RESTRICTED)]),
    })


@pytest.fixture(autouse=True)
def _fresh_caches() -> None:
    lookup._caches.clear()


def test_describe_keeps_declared_value_fields_and_takes_other_names_as_lookups() -> None:
    q = RecordQuery.model_validate({"describe": ["status", "Story  points", "story points", "status"]})
    assert q.describe == ["status", "Story points", "story points"]
    assert q.attribute_lookups == ["Story points", "story points"]


@pytest.mark.parametrize("bad", ["created", "", "x" * 101])
def test_describe_refuses_a_date_field_or_an_unusable_name(bad: str) -> None:
    with pytest.raises(ValidationError):
        RecordQuery.model_validate({"describe": [bad]})


def test_a_lookup_names_each_match_with_its_source_and_says_it_cannot_filter_yet() -> None:
    lines = asyncio.run(lookup.describe_attributes(
        _config(), "org", ["jira-1", "jira-2"], ["story points"], {"jira-1": "Jira EU", "jira-2": "Jira US"}))
    assert lines[0] == 'Attributes named like "story points":'
    assert {"- Story points (number, from Jira EU; key jira-1/c1)",
            "- Story points (number, from Jira US; key jira-2/c1)"} <= set(lines)
    assert lines[-1] == lookup.NOT_FILTERABLE_YET


def test_a_lookup_sees_only_sources_the_asker_reads_and_never_a_restricted_field() -> None:
    lines = asyncio.run(lookup.describe_attributes(_config(), "org", ["jira-1"], ["salary band", "bonus"], {}))
    assert 'No attribute named like "salary band" in the sources you can open.' in lines
    assert 'No attribute named like "bonus" in the sources you can open.' in lines
    assert not any(line.startswith("- ") for line in lines)
    lines = asyncio.run(lookup.describe_attributes(_config(), "org", ["hr-1"], ["bonus"], {}))
    assert 'No attribute named like "bonus" in the sources you can open.' in lines
    assert not any(line.startswith("- ") for line in lines)


def test_an_unreadable_catalog_says_so_rather_than_answering_none() -> None:
    lines = asyncio.run(lookup.describe_attributes(_Config(fails=True), "org", ["jira-1"], ["story points"], {}))
    assert lines == [lookup.LOOKUP_UNAVAILABLE]
    assert asyncio.run(lookup.describe_attributes(None, "org", [], ["x"], {})) == [lookup.LOOKUP_UNAVAILABLE]
    assert asyncio.run(lookup.describe_attributes(None, "org", [], [], {})) == []


def test_the_catalog_lists_its_orgs_directory_never_every_key_nor_an_org_whose_id_starts_alike() -> None:
    config = _config()
    config.data[f"{CATALOG_ROOT}/org-2/jira-9/00000"] = definitions_to_rows([_defn("jira-9", "c1", "Story points")])
    loaded = asyncio.run(GenerationalCatalogStore(config).load("org"))  # type: ignore[arg-type]
    assert sorted({d.connector_id for d in loaded}) == ["hr-1", "jira-1", "jira-2"]
    assert config.full_scans == 0


def test_a_scope_that_cannot_be_read_says_so_and_is_not_cached_as_empty() -> None:
    config = _config()
    config.reads_fail = True
    lines = asyncio.run(lookup.describe_attributes(config, "org", ["jira-1"], ["story points"], {}))
    assert lines == [lookup.LOOKUP_UNAVAILABLE]
    config.reads_fail = False
    lines = asyncio.run(lookup.describe_attributes(config, "org", ["jira-1"], ["story points"], {}))
    assert "- Story points (number, from JIRA; key jira-1/c1)" in lines


def test_lookups_that_miss_the_cache_together_share_one_read() -> None:
    config = _config()

    async def burst() -> None:
        await asyncio.gather(*(lookup.describe_attributes(config, "org", ["jira-1"], ["story points"], {})
                               for _ in range(5)))

    asyncio.run(burst())
    # one load for the five lookups; a load lists the v2 generations, then the v1 pages of scopes not yet in v2
    assert config.listings == 2


def test_render_puts_the_lookup_after_the_values() -> None:
    q = RecordQuery.model_validate({"describe": ["story points"], "limit": 0})
    text = render(q, RecordQueryResult(total=3), attribute_lines=["Attributes named like \"story points\":", "- X"])
    assert text.splitlines()[0].startswith("Total: 3") and text.endswith("- X")


def test_a_catalog_write_the_store_did_not_save_raises() -> None:
    with pytest.raises(StoreWriteFailed):
        asyncio.run(GenerationalCatalogStore(_Config(saves=False)).save_scope(  # type: ignore[arg-type]
            "org", "jira-1", [_defn("jira-1", "c1", "Story points")]))


def test_a_misspelled_field_lists_the_declared_fields_as_before_and_the_nearest_declared_one() -> None:
    from app.modules.retrieval.record_fields import FIELDS

    lines = asyncio.run(lookup.describe_attributes(_config(), "org", ["jira-1"], ["staus"], {}))
    declared = next(line for line in lines if "is not a declared field" in line)
    assert declared.startswith('"staus" is not a declared field')
    assert f"fields: {', '.join(sorted(FIELDS))}" in declared
    assert "did you mean status?" in declared


def test_a_misspelled_attribute_name_gets_the_closest_catalog_matches() -> None:
    lines = asyncio.run(lookup.describe_attributes(_config(), "org", ["jira-1", "jira-2"], ["stroy pionts"], {}))
    assert 'Closest attributes to "stroy pionts":' in lines
    assert "- Story points (number, from JIRA; key jira-1/c1)" in lines
    assert any("is not a declared field" in line for line in lines)


def test_a_misspelling_never_reaches_a_source_the_asker_cannot_read() -> None:
    lines = asyncio.run(lookup.describe_attributes(_config(), "org", ["jira-1"], ["salry band"], {}))
    assert not any("Salary band" in line for line in lines)


def test_a_domain_packs_attribute_is_found_by_the_same_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.record_index import packs
    from app.modules.record_index.pack_api import AttributeType as PackType
    from app.modules.record_index.pack_api import pack_attribute

    registry = packs.PackRegistry()
    monkeypatch.setattr(lookup, "pack_registry", lambda: registry)
    monkeypatch.setattr(registry, "attributes", lambda org_id: [
        pack_attribute("legal", "matter_phase", "Matter phase", PackType.KEYWORD)] if org_id == "org" else [])

    lines = asyncio.run(lookup.describe_attributes(_config(), "org", ["jira-1"], ["matter phase"], {}))
    assert "- Matter phase (keyword, from every source; key */matter_phase)" in lines
    lines = asyncio.run(lookup.describe_attributes(_config(), "other-org", ["jira-1"], ["matter phase"], {}))
    assert not any("Matter phase" in line for line in lines)



def test_a_checkpoint_that_cannot_be_read_raises_rather_than_restarting_the_backfill() -> None:
    from app.modules.record_index.stores import ConfigCheckpointStore

    store = ConfigCheckpointStore(_Config(reads_fail=True))  # type: ignore[arg-type]
    with pytest.raises(ConnectionError):
        asyncio.run(store.load("org", "jira-1"))
    assert asyncio.run(ConfigCheckpointStore(_Config()).load("org", "jira-1")) == {}  # type: ignore[arg-type]


def test_a_misspelt_name_is_matched_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from app.modules.record_index import catalog

    on_loop: list[bool] = []
    real = catalog.closest_by_spelling

    def watched(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        on_loop.append(threading.current_thread() is threading.main_thread())
        return real(*args, **kwargs)

    monkeypatch.setattr(catalog, "closest_by_spelling", watched)
    monkeypatch.setattr(lookup, "closest_by_spelling", watched, raising=False)
    lines = asyncio.run(lookup.describe_attributes(_config(), "org", ["jira-1"], ["Story pionts"], {}))
    assert on_loop == [False]
    assert any("Closest attributes" in line for line in lines)


def test_one_unreadable_scope_leaves_the_other_sources_attributes_found_and_says_which_source_was_not_read() -> None:
    config = config_service()

    async def lines_for(readable: list[str]) -> list[str]:
        lookup._caches.clear()
        return await lookup.describe_attributes(config, "org", readable, ["story points", "sprint"],
                                                {"jira-1": "Jira EU", "jira-2": "Jira US"})

    async def run() -> None:
        store = GenerationalCatalogStore(config)
        await store.save_scope("org", "jira-1", [_defn("jira-1", "c1", "Story points")])
        await store.save_scope("org", "jira-2", [_defn("jira-2", "c2", "Sprint")])
        # The oldest v1-only build saves jira-2 after v2 sealed it: that scope reads as rolled back.
        await v1_build(config).save_scope("org", "jira-2", [frozen.AttributeDefinition(
            key="jira-2/c3", label="Old", type=frozen.AttributeType.KEYWORD, connector_name="JIRA", connector_id="jira-2")])

        lines = await lines_for(["jira-1", "jira-2"])
        assert lookup.LOOKUP_UNAVAILABLE not in lines
        assert "- Story points (number, from Jira EU; key jira-1/c1)" in lines
        assert "Attributes of Jira US could not be read; a name not found here may still be one of them." in lines
        assert 'No attribute named like "sprint" in the sources that could be read.' in lines
        assert not [line for line in lines if "in the sources you can open" in line]

        lines = await lines_for(["jira-1"])
        assert not [line for line in lines if "could not be read" in line], "a source the asker cannot read is not named"
        assert 'No attribute named like "sprint" in the sources you can open.' in lines

    asyncio.run(run())


def test_an_outage_on_another_sources_seal_is_unavailable_and_never_cached_as_a_source_not_read() -> None:
    """A seal the store did not serve is an outage, not a scope whose catalog is bad: describe answers that the lookup
    is unavailable, the process keeps no catalog naming the source as not read, and the next read after the store
    answers finds every attribute."""
    config = config_service()
    real = config.get_config
    down = {"on": False}

    async def seal_down(key: str, *args: object, **kwargs: object) -> object:
        if down["on"] and key == f"{CATALOG_ROOT}/org/jira-2/v2":
            raise ConnectionError("store down")
        return await real(key, *args, **kwargs)

    async def run() -> None:
        store = GenerationalCatalogStore(config)
        await store.save_scope("org", "jira-1", [_defn("jira-1", "c1", "Story points")])
        await store.save_scope("org", "jira-2", [_defn("jira-2", "c2", "Sprint")])
        config.get_config = seal_down  # type: ignore[method-assign]
        lookup._caches.clear()
        down["on"] = True
        lines = await lookup.describe_attributes(config, "org", ["jira-1", "jira-2"], ["sprint"], {"jira-2": "Jira US"})
        assert lines == [lookup.LOOKUP_UNAVAILABLE]
        down["on"] = False
        lines = await lookup.describe_attributes(config, "org", ["jira-1", "jira-2"], ["sprint"], {"jira-2": "Jira US"})
        assert not [line for line in lines if "could not be read" in line]
        assert "- Sprint (number, from Jira US; key jira-2/c2)" in lines

    asyncio.run(run())
