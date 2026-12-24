"""Catalog store invariants: fail-closed v1 copies, page size, per-key epochs, pack 1.0 keys, stale chunks, row
round trips, the byte-bounded cache and uncached pages."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from typing import Any

import pytest

from app.modules.attributes import catalog_store as cs
from app.modules.attributes import keys
from app.modules.attributes.catalog_store import (
    CatalogReadCache,
    GenerationalCatalogStore,
    paginate,
)
from app.modules.attributes.definition import (
    ApplicabilityContext,
    AttributeDefinition,
    AttributeType,
    Capabilities,
    Cardinality,
    ClaimMethod,
    DefinitionStatus,
    Subject,
    ValueClass,
    Visibility,
)
from app.modules.attributes.resolver import (
    ExtractedClaim,
    ResolvedState,
    Review,
    resolve,
)
from app.modules.attributes.rows import definition_from_row, definition_to_row
from app.modules.record_index import packs
from app.modules.record_index.catalog import (
    AttributeCatalog,
    definitions_from_rows,
    definitions_to_rows,
)
from app.modules.record_index.document import build_document
from app.modules.record_index.pack_api import AttributeType as PackType
from app.modules.record_index.pack_api import KindRule, check_pack, pack_attribute
from app.modules.record_index.stores import CATALOG_ROOT
from app.utils.encryption.encryption_service import EncryptionService
from tests.support.in_memory_config import InMemoryConfigService

#: etcd's default request limit.
ETCD_MAX_REQUEST = 1_572_864


class _Config(InMemoryConfigService):
    def __init__(self) -> None:
        super().__init__()
        self.set_kwargs: dict[str, dict[str, Any]] = {}

    async def set_config(self, key: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
        self.set_kwargs[key] = kw
        return await super().set_config(key, value, **kw)

    async def create_config_if_absent(self, key: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
        self.set_kwargs[key] = {**kw, "create_only": True}
        return await super().create_config_if_absent(key, value, **kw)


def _store(config: _Config, **kw: Any) -> GenerationalCatalogStore:  # noqa: ANN401
    return GenerationalCatalogStore(config, **kw)  # type: ignore[arg-type]


def _d(field_id: str = "cf1", **kw: Any) -> AttributeDefinition:  # noqa: ANN401
    base: dict[str, Any] = {"key": f"j-1/{field_id}", "label": "Field", "type": AttributeType.KEYWORD,
                            "connector_name": "JIRA", "connector_id": "j-1"}
    base.update(kw)
    return AttributeDefinition(**base)


# ---- a v1-only reader never sees a fail-closed definition ---------------------------------------------------

def test_a_row_only_or_restricted_definition_never_reaches_a_v1_reader() -> None:
    config = _Config()
    plain, row_only, restricted = _d("plain"), _d("rowonly", row_only=True), _d("secret", visibility=Visibility.RESTRICTED)
    asyncio.run(_store(config).save_scope("org", "j-1", [plain, row_only, restricted]))
    v1 = AttributeCatalog("org")
    v1.add(definitions_from_rows(config.values[f"{CATALOG_ROOT}/org/j-1/00000"]))
    assert [d.key for d in v1.visible(["j-1"])] == ["j-1/plain"]
    doc = build_document({"_key": "r1", "connectorId": "j-1"}, org_id="org", record_version=1, access={}, catalog=v1,
                         source_attributes={"j-1/rowonly": "per-row value", "j-1/secret": "x", "j-1/plain": "ok"})
    assert doc.attr_kw == ["j-1/plain=ok"]
    # The v2 reader still holds all three, each with its flag.
    loaded = {d.key: d for d in asyncio.run(_store(config).load("org"))}
    assert loaded["j-1/rowonly"].row_only and loaded["j-1/secret"].visibility is Visibility.RESTRICTED


# ---- a page fits etcd as the encrypted store writes it ------------------------------------------------------

@pytest.mark.parametrize("text", ["日本語のフィールド説明", "📈🚀✅🔒", "plain ascii text"])
def test_every_page_fits_etcd_as_stored_whatever_the_script(text: str) -> None:
    rows = [definition_to_row(_d(f"f{i}", label=(text * 40)[:200], description=(text * 200)[:1000]))
            for i in range(500)]
    cipher = EncryptionService("aes-256-gcm", "ab" * 32, logging.getLogger(__name__))
    pages = paginate(rows)
    assert sum(len(p) for p in pages) == 500
    for page in pages:
        stored = cipher.encrypt(json.dumps(page))
        assert len(stored) + 256 < ETCD_MAX_REQUEST, len(stored)


# ---- per-key epochs across migration and removal --------------------------------------------------------------

def test_the_first_v2_save_bumps_a_key_whose_shape_differs_from_its_v1_page() -> None:
    config = _Config()
    config.values[f"{CATALOG_ROOT}/org/j-1/00000"] = definitions_to_rows([_d("cf1"), _d("cf2")])
    asyncio.run(_store(config).save_scope("org", "j-1", [_d("cf1", row_only=True), _d("cf2")]))
    epochs = {d.key: d.key_epoch for d in asyncio.run(_store(config).load("org"))}
    assert epochs == {"j-1/cf1": 1, "j-1/cf2": 0}


def test_a_key_removed_then_added_back_with_another_shape_is_bumped() -> None:
    config = _Config()
    store = _store(config)
    asyncio.run(store.save_scope("org", "j-1", [_d("f0"), _d("keep")]))
    asyncio.run(store.save_scope("org", "j-1", [_d("keep")]))
    asyncio.run(store.save_scope("org", "j-1", [_d("f0", row_only=True), _d("keep")]))
    epochs = {d.key: (d.row_only, d.key_epoch) for d in asyncio.run(_store(config).load("org"))}
    assert epochs["j-1/f0"] == (True, 1) and epochs["j-1/keep"] == (False, 0)


# ---- the 1.0 key grammar still loads; 1.1 keys keep the namespace ------------------------------

class _Pack:
    def __init__(self, name: str, version: str, attrs: list[AttributeDefinition]) -> None:
        self.name, self.contract_version, self._attrs = name, version, attrs

    def attributes(self, org_id: str) -> list[AttributeDefinition]:
        return self._attrs

    def kinds(self, org_id: str, connector_name: str, connector_id: str) -> list[KindRule]:
        return []

    def resolvers(self) -> dict[str, object]:
        return {}


def test_a_1_0_pack_with_a_dotted_bare_key_still_loads() -> None:
    pack = _Pack("support_desk", "1.0", [pack_attribute("support_desk", "sla.hours", "SLA hours", PackType.NUMBER)])
    assert check_pack(pack) == []
    registry = packs.PackRegistry()
    registry.register(pack)  # type: ignore[arg-type]
    assert [a.key for a in registry.attributes("org")] == ["*/sla.hours"]


def test_a_1_1_pack_key_with_several_parts_or_an_empty_field_is_refused() -> None:
    multi = AttributeDefinition(key="*/legal.x:y", label="X", type=AttributeType.KEYWORD, connector_name="",
                                connector_id="*", origin="pack:legal")
    assert any("several parts" in p for p in check_pack(_Pack("legal", "1.1", [multi])))
    with pytest.raises(keys.InvalidKey):
        keys.pack_key("pk", "")


# ---- a stale chunk is unknown whatever else is known ----------------------------------------------------------

def test_a_stale_chunk_with_no_source_value_is_unknown_never_absent_nor_extracted() -> None:
    d = AttributeDefinition(key="*/team", label="Team", type=AttributeType.KEYWORD, connector_name="",
                            connector_id="*", origin="pack:core",
                            claim_methods=(ClaimMethod.CONNECTOR, ClaimMethod.EXTRACTED))
    assert resolve(d, connector_value=None, connector_stale=True).state is ResolvedState.UNKNOWN
    claim = ExtractedClaim("Billing", 0.99, "team@1", Review.AUTO, "rev")
    got = resolve(d, connector_value=None, connector_stale=True, extracted=[claim], content_rev="rev")
    assert got.state is ResolvedState.UNKNOWN and got.value is None


# ---- every keyword-only field survives a row and a store round trip -------------------------------------

RICH = _d(
    "rich", type=AttributeType.ENUM, origin="discovered:team@2", visibility=Visibility.RESTRICTED,
    hidden_aliases=("cf[1]",), subject=Subject.RECORD_GROUP, cardinality=Cardinality.MANY,
    value_class=ValueClass.OPEN, enum_values=(("1", "Gold"),), unit="USD", semantic_label="status",
    capabilities=Capabilities(filterable=True, facetable=False, sortable=True, searchable=True, retrievable=False),
    claim_methods=(ClaimMethod.EXTRACTED, ClaimMethod.CORRECTION), row_only=True, volatile=True, history=True,
    applicability=(ApplicabilityContext(connector="j-1", record_group="P", record_type="Bug", form="f",
                                        object_type="o"),),
    values_chunk=3, status=DefinitionStatus.DEPRECATED, supersedes="j-1/old",
)


def test_the_sample_sets_every_stored_field_away_from_its_default() -> None:
    plain = _d("rich")
    stored = [f.name for f in dataclasses.fields(AttributeDefinition) if f.compare]
    assert [n for n in stored if getattr(RICH, n) == getattr(plain, n) and n not in ("key", "label", "connector_name",
                                                                                     "connector_id", "description",
                                                                                     "aliases")] == []


def test_every_field_round_trips_through_a_row_and_through_the_store() -> None:
    assert definition_from_row(definition_to_row(RICH)) == RICH
    config = _Config()
    asyncio.run(_store(config).save_scope("org", "j-1", [RICH]))
    assert asyncio.run(_store(config).load("org")) == [RICH]


# ---- the cache evicts least recently used generations to stay within its bytes -------------------------

def test_the_read_cache_evicts_the_least_recently_used_generation() -> None:
    cache = CatalogReadCache(max_bytes=250)
    defs = (_d(),)
    cache.put("o", "s", "g1", defs, 100)
    cache.put("o", "s", "g2", defs, 100)
    assert cache.get("o", "s", "g1") == defs
    cache.put("o", "s", "g3", defs, 100)
    assert cache.get("o", "s", "g2") is None
    assert cache.get("o", "s", "g1") == defs and cache.get("o", "s", "g3") == defs
    assert cache.size_bytes == 200 <= 250


# ---- pages never enter the process config cache -------------------------------------------------------------

def test_catalog_pages_are_written_outside_the_config_cache() -> None:
    config = _Config()
    asyncio.run(_store(config).save_scope("org", "j-1", [_d()]))
    pages = [k for k in config.set_kwargs if k.startswith(f"{cs.V2_ROOT}/org/j-1/g/")]
    assert pages and all(config.set_kwargs[k].get("keep_in_cache") is False for k in pages)


def test_generation_pages_are_created_never_overwritten() -> None:
    config = _Config()
    asyncio.run(_store(config).save_scope("org", "j-1", [_d()]))
    pages = [k for k in config.set_kwargs if k.startswith(f"{cs.V2_ROOT}/org/j-1/g/")]
    assert pages and all(config.set_kwargs[k].get("create_only") for k in pages)
