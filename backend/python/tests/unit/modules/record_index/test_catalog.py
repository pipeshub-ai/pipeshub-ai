"""The attribute catalog (``app.modules.record_index.catalog``): lookup among thousands, per-source labels, visibility."""

from __future__ import annotations

import asyncio
import random

import pytest

from app.modules.record_index import catalog as cat
from app.modules.record_index.catalog import (
    ANY_SOURCE,
    AttributeCatalog,
    AttributeDefinition,
    AttributeType,
    InvalidAttribute,
    Visibility,
    attribute_key,
)

_WORDS = ("alpha", "bravo", "cost", "delta", "region", "level", "owner", "phase", "score", "risk", "segment", "budget",
          "quarter", "channel", "vendor", "platform", "release", "impact", "business", "severity", "estimate", "team")


def _definition(connector: str, field_id: str, label: str, **kw: object) -> AttributeDefinition:
    return AttributeDefinition(key=attribute_key(connector, field_id), label=label, type=kw.pop("type", AttributeType.KEYWORD),
                               connector_name=str(kw.pop("connector_name", "JIRA")), connector_id=connector, **kw)


def _five_thousand(connector: str = "jira-1") -> list[AttributeDefinition]:
    rng = random.Random(20261108)
    out = []
    for i in range(5_000):
        label = " ".join(rng.sample(_WORDS, 3)) + f" {i}"
        out.append(_definition(connector, f"customfield_{10_000 + i}", label))
    return out


def test_a_custom_field_is_found_by_its_label_among_five_thousand() -> None:
    catalog = AttributeCatalog("org")
    catalog.add(_five_thousand())
    target = _definition("jira-1", "customfield_99999", "Business Impact Rating")
    catalog.add([target])

    for asked in ("business impact rating", "Business Impact", "impact rating", "customfield_99999"):
        matches = catalog.search(asked, ["jira-1"])
        assert matches, asked
        assert matches[0].definition.key == target.key, asked
        assert len(matches) <= cat.MAX_MATCHES


def test_an_exact_label_outranks_a_label_that_only_starts_the_same() -> None:
    catalog = AttributeCatalog("org")
    catalog.add([_definition("jira-1", "c1", "Story points estimate"), _definition("jira-1", "c2", "Story points")])
    assert [m.definition.field_id for m in catalog.search("story points", ["jira-1"])] == ["c2", "c1"]


def test_the_same_name_in_two_sources_stays_two_attributes() -> None:
    catalog = AttributeCatalog("org")
    catalog.add([_definition("jira-1", "customfield_10016", "Story points"),
                 _definition("jira-2", "customfield_10016", "Story points")])
    keys = {m.definition.key for m in catalog.search("story points", ["jira-1", "jira-2"])}
    assert keys == {"jira-1/customfield_10016", "jira-2/customfield_10016"}


def test_a_source_the_asker_cannot_read_shows_no_attribute() -> None:
    catalog = AttributeCatalog("org")
    catalog.add([_definition("jira-1", "c1", "Story points"), _definition("hr-1", "c2", "Salary band")])
    assert catalog.search("salary band", ["jira-1"]) == []
    assert [m.definition.key for m in catalog.search("salary band", ["hr-1"])] == ["hr-1/c2"]


def test_a_restricted_attribute_is_never_shown() -> None:
    catalog = AttributeCatalog("org")
    catalog.add([_definition("sf-1", "Margin__c", "Margin", visibility=Visibility.RESTRICTED)])
    assert catalog.search("margin", ["sf-1"]) == []
    assert catalog.visible(["sf-1"]) == []


def test_a_pack_attribute_is_seen_by_whoever_reads_any_source() -> None:
    catalog = AttributeCatalog("org")
    catalog.add([AttributeDefinition(key="*/matter_phase", label="Matter phase", type=AttributeType.KEYWORD,
                                     connector_name="", connector_id=ANY_SOURCE, origin="pack:legal")])
    assert [m.definition.key for m in catalog.search("matter phase", ["jira-1"])] == ["*/matter_phase"]


def test_an_empty_or_unmatched_lookup_finds_nothing() -> None:
    catalog = AttributeCatalog("org")
    catalog.add([_definition("jira-1", "c1", "Story points")])
    assert catalog.search("   ", ["jira-1"]) == []
    assert catalog.search("story bananas", ["jira-1"]) == []


@pytest.mark.parametrize("scope,field_id", [("", "x"), ("jira", ""), ("jira", "a=b"), ("jira", "a b")])
def test_a_key_that_cannot_be_an_index_keyword_is_refused(scope: str, field_id: str) -> None:
    with pytest.raises(InvalidAttribute):
        attribute_key(scope, field_id)


def test_a_definition_scoped_to_another_connector_is_refused() -> None:
    with pytest.raises(InvalidAttribute):
        AttributeDefinition(key="jira-2/c1", label="X", type=AttributeType.NUMBER, connector_name="JIRA", connector_id="jira-1")


def test_definitions_survive_the_store_and_unreadable_rows_are_dropped() -> None:
    d = _definition("jira-1", "c1", "Story points", type=AttributeType.NUMBER, aliases=("sp",))
    rows = [*cat.definitions_to_rows([d]), {"key": "broken"}, "nonsense", {**cat.definitions_to_rows([d])[0], "type": "blob"}]
    assert cat.definitions_from_rows(rows) == [d]
    assert cat.definitions_from_rows(None) == []


def test_the_cache_reads_the_store_once_within_its_lifetime() -> None:
    store = cat.InMemoryCatalogStore()
    calls = 0
    real_load = store.load

    async def counting(org_id: str) -> list[AttributeDefinition]:
        nonlocal calls
        calls += 1
        return await real_load(org_id)

    store.load = counting  # type: ignore[method-assign]

    async def run() -> None:
        await store.save_scope("org", "jira-1", [_definition("jira-1", "c1", "Story points")])
        cache = cat.CatalogCache(store, ttl=60)
        first = await cache.catalog("org")
        second = await cache.catalog("org")
        assert first is second and calls == 1
        cache.invalidate("org")
        await cache.catalog("org")
        assert calls == 2

    asyncio.run(run())
