"""Named-entity graph methods against a real Neo4j and a real ArangoDB.

One parameterized contract: every case must return the same answer on both
backends. Writes go through the production NamedEntityGraphWriter, so the
strict Arango schemas and the Neo4j MERGE paths are exercised as shipped.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && pytest tests/integration/graph_db/test_named_entity_graph_contract.py -m integration
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.modules.named_entities.domain.kinds import EntityKind
from app.modules.named_entities.domain.models import (
    Mention,
    NamedEntity,
)
from app.modules.named_entities.domain.values import DateRangeValue, MoneyValue
from app.modules.named_entities.graph_ops import NamedEntityQuery
from app.modules.named_entities.graph_writer import (
    NamedEntityGraphWriter,
    node_document,
)
from app.modules.named_entities.keys import named_entity_key
from app.modules.named_entities.resolution import ResolvedEntity
from app.modules.named_entities.sweep import NamedEntitySweeper
from app.services.graph_db.copy_fence import CopyFence, CopyFenceError
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("named-entity-graph-it")
ARANGO_DB = "named_entity_graph_it"
NODES = CollectionNames.NAMED_ENTITIES.value
EDGES = CollectionNames.MENTIONS_ENTITY.value
VALUES = CollectionNames.VALUE_MENTIONS.value
RETRIES = CollectionNames.NAMED_ENTITY_PERSIST_RETRIES.value
RECORDS = CollectionNames.RECORDS.value
RECORD_ENTITY_FIELDS = (
    "entityExtractionStatus", "lastEntityExtractionTimestamp", "entityExtractionStrategy", "entityExtractorVersion",
)


async def _record_untouched(provider: IGraphDBProvider, record: str) -> bool:
    doc = await provider.get_document(record, RECORDS)
    return not any(doc.get(name) is not None for name in RECORD_ENTITY_FIELDS)


@contextlib.asynccontextmanager
async def _backend(name: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    try:
        provider = await (connect_neo4j(logger, monkeypatch) if name == "neo4j" else connect_arango(logger, ARANGO_DB))
    except Exception as exc:
        backend_unavailable(name, exc)
    try:
        yield provider
    finally:
        await provider.disconnect()


@contextlib.asynccontextmanager
async def named_entity_graph(backend: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[IGraphDBProvider, str, str]]:
    """The provider, an org of its own and the backend's name; the org's documents are removed afterwards."""
    org_id = f"org-ne-{uuid.uuid4().hex[:10]}"
    async with _backend(backend, monkeypatch) as provider:
        try:
            yield provider, org_id, backend
        finally:
            await _cleanup(provider, org_id, backend)


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[IGraphDBProvider, str, str]]:
    async with named_entity_graph(request.param, monkeypatch) as world:
        yield world


async def _cleanup(provider: IGraphDBProvider, org_id: str, backend: str) -> None:
    if backend == "neo4j":
        await provider.execute_query(
            "MATCH (n) WHERE n.orgId = $org DETACH DELETE n", {"org": org_id},
        )
        return
    await provider.execute_query(
        f"FOR e IN {EDGES} FILTER e.orgId == @org REMOVE e IN {EDGES}", {"org": org_id},
    )
    for collection in (NODES, VALUES, RETRIES, RECORDS):
        await provider.execute_query(
            f"FOR d IN {collection} FILTER d.orgId == @org REMOVE d IN {collection}", {"org": org_id},
        )


def _ms(year: int, month: int, day: int) -> int:
    return int(datetime(year, month, day, tzinfo=UTC).timestamp() * 1000)


def _mention(surface: str) -> Mention:
    return Mention(block_index=0, char_start=0, char_end=len(surface), surface=surface, extractor="value")


def _quarter(org_id: str) -> ResolvedEntity:
    entity = NamedEntity(
        kind=EntityKind.DATE_RANGE,
        display_name="Q3 FY25",
        norm_key="2025-07-01/2025-10-01",
        value=DateRangeValue(start_ms=_ms(2025, 7, 1), end_ms=_ms(2025, 10, 1), granularity="quarter", timex="2025-Q3"),
        mentions=[_mention("Q3 FY25")],
    )
    return ResolvedEntity(entity=entity, graph_key=named_entity_key(org_id, entity.kind.value, entity.norm_key))


def _amount(org_id: str, amount: str, currency: str = "USD", high: str | None = None) -> ResolvedEntity:
    value = Decimal(amount)
    entity = NamedEntity(
        kind=EntityKind.CURRENCY,
        display_name=f"{currency} {amount}" + (f"-{high}" if high else ""),
        norm_key=f"{currency}:{amount}" + (f"..{high}" if high else ""),
        value=MoneyValue(
            amount=value, amount_float=float(value), currency=currency,
            amount_high=Decimal(high) if high else None,
        ),
        mentions=[_mention(f"{currency} {amount}")],
    )
    return ResolvedEntity(entity=entity, graph_key=named_entity_key(org_id, entity.kind.value, entity.norm_key))


def _duration(org_id: str, surface: str) -> ResolvedEntity:
    from app.modules.named_entities.normalizers.dates import (
        NormalizationContext,
        normalize_temporal,
    )

    value = normalize_temporal(EntityKind.DURATION, surface, NormalizationContext())
    entity = NamedEntity(
        kind=EntityKind.DURATION, display_name=surface, norm_key=f"duration:{value.iso}", value=value,
        mentions=[_mention(surface)],
    )
    return ResolvedEntity(entity=entity, graph_key=named_entity_key(org_id, entity.kind.value, entity.norm_key))


def _org(org_id: str, name: str) -> ResolvedEntity:
    entity = NamedEntity(kind=EntityKind.ORGANIZATION, display_name=name, norm_key=name.casefold(), mentions=[_mention(name)])
    return ResolvedEntity(entity=entity, graph_key=named_entity_key(org_id, entity.kind.value, entity.norm_key))


async def _records(provider: IGraphDBProvider, org_id: str, count: int, connector_id: str = "") -> list[str]:
    ids = [f"{org_id}-rec-{connector_id}{i}" for i in range(count)]
    await provider.batch_upsert_nodes([
        {
            "id": record_id, "orgId": org_id, "recordName": f"Doc {i}",
            "externalRecordId": record_id, "recordType": "FILE", "origin": "CONNECTOR",
            "connectorId": connector_id or f"{org_id}-conn", "virtualRecordId": f"v-{record_id}",
            "createdAtTimestamp": get_epoch_timestamp_in_ms(),
        }
        for i, record_id in enumerate(ids)
    ], RECORDS)
    return ids


def _writer(provider: IGraphDBProvider) -> NamedEntityGraphWriter:
    return NamedEntityGraphWriter(provider, GraphDataStore(logger, provider), logger)


async def test_schema_creates_named_entity_indexes(graph) -> None:
    provider, _, backend = graph
    if backend == "neo4j":
        rows = await provider.execute_query("SHOW INDEXES YIELD name RETURN name", {})
        names = {row["name"] for row in rows or []}
        assert {
            "named_entity_org_kind_norm", "mentions_entity_org", "value_mention_record", "value_mention_org_kind_start",
        } <= names
        return
    fields = [tuple(index.get("fields", [])) for index in await provider.http_client.get_indexes(NODES)]
    assert ("orgId", "kind", "normKey") in fields
    values = await provider.http_client.get_indexes(VALUES)
    assert ("recordId",) in {tuple(index.get("fields", [])) for index in values}
    sparse = {tuple(index["fields"]) for index in values if index.get("sparse")}
    assert {("orgId", "kind", "startMs"), ("orgId", "currency", "amountFloat")} <= sparse


async def test_concurrent_create_if_absent_converges_on_one_node(graph) -> None:
    provider, org_id, _ = graph
    resolved = _org(org_id, "Acme")
    now = get_epoch_timestamp_in_ms()
    await asyncio.gather(*(
        provider.create_named_entities_if_absent([node_document(org_id, resolved, now + i)]) for i in range(6)
    ))
    found = await provider.find_named_entities(org_id, "organization", ["acme"])
    assert len(found) == 1


async def test_aliases_are_partitioned_per_kind(graph) -> None:
    provider, org_id, _ = graph
    org = _org(org_id, "Acme")
    await provider.create_named_entities_if_absent([node_document(org_id, org, get_epoch_timestamp_in_ms())])
    await provider.add_named_entity_aliases(org_id, "organization", org.graph_key, ["ACME Corp"], ["acme corp"])
    assert len(await provider.find_named_entities(org_id, "organization", ["acme corp"])) == 1
    assert await provider.find_named_entities(org_id, "product", ["acme corp"]) == []
    assert await provider.find_named_entities(f"{org_id}-other", "organization", ["acme corp"]) == []


async def test_a_learned_alias_is_found_on_the_one_node_that_carries_it(graph) -> None:
    provider, org_id, _ = graph
    full, short = _org(org_id, "Pinecrest Hospitality"), _org(org_id, "Pinecrest")
    now = get_epoch_timestamp_in_ms()
    await provider.create_named_entities_if_absent([node_document(org_id, item, now) for item in (full, short)])
    await provider.add_named_entity_aliases(org_id, "organization", full.graph_key, ["Pinecrest"], ["pinecrest"])

    rows = await provider.find_named_entities_by_alias(
        org_id, [("organization", "pinecrest"), ("organization", "pinecrest hospitality"), ("product", "pinecrest")],
    )
    # The short node's own key is not an alias of it; only the full node carries "pinecrest".
    assert [(row["key"], row["id"]) for row in rows] == [("pinecrest", full.graph_key)]
    (by_id,) = await provider.get_named_entities_by_ids(org_id, [full.graph_key])
    assert set(by_id["normalizedAliases"]) == {"pinecrest hospitality", "pinecrest"}
    assert await provider.find_named_entities_by_alias(f"{org_id}-other", [("organization", "pinecrest")]) == []


async def test_a_reprojection_is_due_now_counts_no_failure_and_keeps_a_pending_job(graph) -> None:
    provider, org_id, _ = graph
    await provider.schedule_named_entity_reproject(org_id, f"{org_id}-r1")
    await provider.schedule_named_entity_reextract(org_id, f"{org_id}-r2")
    await provider.schedule_named_entity_reproject(org_id, f"{org_id}-r2")

    due = {row["recordId"]: row for row in await provider.get_due_named_entity_persist_retries(10)}
    assert due[f"{org_id}-r1"]["attempts"] == 0
    # The pending re-extraction is untouched: still a re-extraction job.
    assert f"{org_id}-r2" not in due
    assert f"{org_id}-r2" in {row["recordId"] for row in await provider.get_due_named_entity_persist_retries(10, reextract=True)}


async def test_range_and_overlap_queries_return_the_same_records(graph) -> None:
    provider, org_id, _ = graph
    first, second = await _records(provider, org_id, 2)
    writer = _writer(provider)
    await writer.write(org_id, first, [_quarter(org_id), _amount(org_id, "1250")])
    await writer.write(org_id, second, [_amount(org_id, "90000"), _amount(org_id, "1250", "EUR")])

    august = NamedEntityQuery(kinds=["date_range"], date_start_ms=_ms(2025, 8, 1), date_end_ms=_ms(2025, 8, 2))
    hits = await provider.get_records_for_named_entities(org_id, None, august)
    assert {hit["recordId"] for hit in hits["hits"]} == {first}
    assert hits["truncated"] is False

    after = NamedEntityQuery(kinds=["date_range"], date_start_ms=_ms(2025, 10, 1), date_end_ms=_ms(2025, 11, 1))
    assert (await provider.get_records_for_named_entities(org_id, None, after))["hits"] == []

    usd = NamedEntityQuery(kinds=["currency"], amount_min=1000, amount_max=100_000, currency="USD")
    hits = await provider.get_records_for_named_entities(org_id, None, usd)
    assert {hit["recordId"] for hit in hits["hits"]} == {first, second}

    eur = NamedEntityQuery(currency="EUR", amount_min=0, amount_max=10_000)
    assert {hit["recordId"] for hit in (await provider.get_records_for_named_entities(org_id, None, eur))["hits"]} == {second}

    any_currency = NamedEntityQuery(kinds=["currency"], amount_min=1000, amount_max=2000)
    hits = await provider.get_records_for_named_entities(org_id, None, any_currency)
    assert {hit["recordId"] for hit in hits["hits"]} == {first, second}

    # Constraints hold per record: a date and an amount are two entities of one record.
    amount_and_date = NamedEntityQuery(
        amount_min=1000, amount_max=2000, date_start_ms=_ms(2025, 8, 1), date_end_ms=_ms(2025, 8, 2),
    )
    hits = await provider.get_records_for_named_entities(org_id, None, amount_and_date)
    assert [hit["recordId"] for hit in hits["hits"]] == [first]
    no_record_has_both = NamedEntityQuery(
        amount_min=90_000, amount_max=90_000, date_start_ms=_ms(2025, 8, 1), date_end_ms=_ms(2025, 8, 2),
    )
    assert (await provider.get_records_for_named_entities(org_id, None, no_record_has_both))["hits"] == []


async def test_an_amount_range_matches_any_window_it_overlaps(graph) -> None:
    provider, org_id, _ = graph
    ranged, exact = await _records(provider, org_id, 2)
    writer = _writer(provider)
    # "$5-10M" and an exact $5M.
    await writer.write(org_id, ranged, [_amount(org_id, "5000000", high="10000000")])
    await writer.write(org_id, exact, [_amount(org_id, "5000000")])

    async def found(low: float, high: float) -> set[str]:
        query = NamedEntityQuery(kinds=["currency"], amount_min=low, amount_max=high, currency="USD")
        return {hit["recordId"] for hit in (await provider.get_records_for_named_entities(org_id, None, query))["hits"]}

    assert await found(8_000_000, 12_000_000) == {ranged}
    assert await found(4_000_000, 5_000_000) == {ranged, exact}
    assert await found(10_000_000, 10_000_000) == {ranged}
    assert await found(11_000_000, 20_000_000) == set()
    assert await found(1_000_000, 4_999_999) == set()
    in_window = await provider.get_named_entity_values_in_records(
        org_id, NamedEntityQuery(amount_min=8_000_000, amount_max=9_000_000), [ranged, exact],
    )
    assert set(in_window) == {ranged}


async def test_name_filter_narrows_and_an_oversized_match_is_truncated(graph) -> None:
    provider, org_id, _ = graph
    first, second = await _records(provider, org_id, 2)
    writer = _writer(provider)
    await writer.write(org_id, first, [_org(org_id, "Acme Robotics")])
    await writer.write(org_id, second, [_org(org_id, "Globex")])

    by_name = NamedEntityQuery(kinds=["organization"], name_prefix="acme")
    hits = await provider.get_records_for_named_entities(org_id, None, by_name)
    assert [
        (hit["recordId"], hit["virtualRecordId"], hit["connectorId"]) for hit in hits["hits"]
    ] == [(first, f"v-{first}", f"{org_id}-conn")]
    page = await provider.query_named_entities(org_id, NamedEntityQuery(name_prefix="ACME"))
    assert [entity["name"] for entity in page["entities"]] == ["Acme Robotics"]

    everything = NamedEntityQuery(kinds=["organization"])
    capped = await provider.get_records_for_named_entities(org_id, None, everything, limit=1)
    assert capped == {"hits": [], "truncated": True}


async def test_a_time_range_keeps_only_the_matched_records_inside_it(graph) -> None:
    """The turn's dates hold a value or name filter in the store's query: by name, by entity id and within readable
    ids alike. Another org's records inside the dates never come back."""
    provider, org_id, backend = graph
    inside, outside, undated = f"{org_id}-in", f"{org_id}-out", f"{org_id}-undated"
    other_org = f"{org_id}-other"
    stamps = {inside: 1_500, outside: 9_000, undated: None}
    await provider.batch_upsert_nodes([
        {
            "id": record_id, "orgId": org_id, "recordName": record_id, "externalRecordId": record_id,
            "recordType": "FILE", "origin": "CONNECTOR", "connectorId": f"{org_id}-conn",
            "virtualRecordId": f"v-{record_id}", "createdAtTimestamp": 1,
            **({"sourceCreatedAtTimestamp": ts, "sourceLastModifiedTimestamp": ts} if ts is not None else {}),
        }
        for record_id, ts in stamps.items()
    ], RECORDS)
    # Cleaned up whatever fails below, the other org's records too.
    try:
        (theirs,) = await _records(provider, other_org, 1)
        writer = _writer(provider)
        for record_id in stamps:
            await writer.write(org_id, record_id, [_org(org_id, "Acme Robotics")])
        await writer.write(other_org, theirs, [_org(other_org, "Acme Robotics")])
        await provider.batch_upsert_nodes([{
            "id": theirs, "orgId": other_org, "recordName": theirs, "externalRecordId": theirs, "recordType": "FILE",
            "origin": "CONNECTOR", "connectorId": f"{other_org}-conn", "virtualRecordId": f"v-{theirs}",
            "createdAtTimestamp": 1, "sourceCreatedAtTimestamp": 1_500, "sourceLastModifiedTimestamp": 1_500,
        }], RECORDS)
        by_name = NamedEntityQuery(kinds=["organization"], name_prefix="acme")
        window = {"source_created_after_ms": 1_000, "source_created_before_ms": 2_000}

        async def found(org: str = org_id, **options: object) -> set[str]:
            out = await provider.get_records_for_named_entities(org, options.pop("ids", None), options.pop("q", by_name), **options)
            assert out["truncated"] is False
            return {hit["recordId"] for hit in out["hits"]}

        assert await found() == set(stamps)
        assert await found(time_range=window) == {inside}
        assert await found(time_range={"source_created_after_ms": 1_000}) == {inside, outside}
        assert await found(time_range={"source_updated_before_ms": 2_000}) == {inside}
        key = _org(org_id, "Acme Robotics").graph_key
        assert await found(ids=[key], q=None, time_range=window) == {inside}
        assert await found(within=[outside, undated], time_range=window) == set()
        assert await found(within=[inside, outside], time_range=window) == {inside}
        # Another org's record inside the dates, named or listed as readable, is never a hit.
        assert await found(within=[inside, theirs], time_range=window) == {inside}
        assert await found(other_org, time_range=window) == {theirs}
        assert theirs not in await found(time_range=window)
    finally:
        await _cleanup(provider, other_org, backend)


@pytest.mark.parametrize("graph", ["arango"], indirect=True)
async def test_entity_filter_lookups_read_through_indexes(graph) -> None:
    """These run on every entity-filtered search: a collection scan here reads
    every org's mention edges or value rows."""
    provider, org_id, backend = graph
    from app.modules.named_entities.graph_ops import (
        _AQL_BIND,
        NODE_RECORDS_AQL,
        VALUE_RECORDS_AQL,
    )

    (first,) = await _records(provider, org_id, 1)
    acme = _org(org_id, "Acme")
    await _writer(provider).write(org_id, first, [acme, _amount(org_id, "1250")])

    client = provider.http_client
    session = await client._get_session()

    async def plan(statement: str, sent: dict) -> list[dict]:
        binds = {name: value for name, value in sent.items() if name in set(_AQL_BIND.findall(statement))}
        async with session.post(
            f"{client.base_url}/_db/{client.database}/_api/explain", json={"query": statement, "bindVars": binds}
        ) as resp:
            return (await resp.json())["plan"]["nodes"]

    nodes = await plan(NODE_RECORDS_AQL, {"orgId": org_id, "targets": [f"{NODES}/{acme.graph_key}"], "limit": 10})
    assert [node["type"] for node in nodes if node.get("collection") == EDGES] == ["IndexNode"]
    values = await plan(VALUE_RECORDS_AQL, {
        "orgId": org_id, "within": False, "candidates": [], "limit": 10, "kinds": [],
        "dateStart": None, "dateEnd": None, "amountMin": 1000, "amountMax": 2000, "currency": "USD",
        "quantityMin": None, "quantityMax": None, "dimension": "", "percentMin": None, "percentMax": None,
    })
    assert [node["type"] for node in values if node.get("collection") == VALUES] == ["IndexNode"]

    hits = await provider.get_records_for_named_entities(org_id, [acme.graph_key], None)
    assert [hit["recordId"] for hit in hits["hits"]] == [first]
    other_org = await provider.get_records_for_named_entities(f"{org_id}-other", [acme.graph_key], None)
    assert other_org == {"hits": [], "truncated": False}
    usd = NamedEntityQuery(amount_min=1000, amount_max=2000, currency="USD")
    assert (await provider.get_records_for_named_entities(f"{org_id}-other", None, usd))["hits"] == []


async def test_writer_reconciles_and_leaves_the_record_fields_alone(graph) -> None:
    provider, org_id, _ = graph
    (record,) = await _records(provider, org_id, 1)
    writer = _writer(provider)
    await writer.write(org_id, record, [_org(org_id, "Acme"), _org(org_id, "Globex")])
    await writer.write(org_id, record, [_org(org_id, "Acme")])
    names = sorted(row["name"] for row in await provider.get_named_entities_for_record(record))
    assert names == ["Acme"]
    assert await _record_untouched(provider, record)


async def test_the_mention_copy_runs_only_while_both_records_hold_the_revision_it_was_read_against(graph) -> None:
    """With a fence the copy writes while both records hold the revisions the settle read, and a record on another revision
    raises with nothing written (the copy stays owed). A record with no revision holds the empty one."""
    provider, org_id, _ = graph
    source, ok, moved, twin_moved, bare_source, bare_target = await _records(provider, org_id, 6)
    await _writer(provider).write(org_id, source, [_org(org_id, "Acme")])
    await _writer(provider).write(org_id, bare_source, [_org(org_id, "Globex")])
    for key, rev in ((source, "r1"), (ok, "r1"), (moved, "r2"), (twin_moved, "r1")):
        assert await provider.update_node(key, RECORDS, {"contentRev": rev})

    assert await provider.copy_named_entity_mentions(source, ok, fence=CopyFence(target_rev="r1", source_rev="r1")) == 1
    with pytest.raises(CopyFenceError):
        await provider.copy_named_entity_mentions(source, moved, fence=CopyFence(target_rev="r1", source_rev="r1"))
    with pytest.raises(CopyFenceError):
        await provider.copy_named_entity_mentions(source, twin_moved, fence=CopyFence(target_rev="r1", source_rev="r0"))
    assert await provider.copy_named_entity_mentions(bare_source, bare_target, fence=CopyFence(target_rev="", source_rev="")) == 1
    with pytest.raises(CopyFenceError):
        await provider.copy_named_entity_mentions(source, f"{org_id}-missing", fence=CopyFence(target_rev="r1", source_rev="r1"))

    assert [row["name"] for row in await provider.get_named_entities_for_record(ok)] == ["Acme"]
    assert [row["name"] for row in await provider.get_named_entities_for_record(bare_target)] == ["Globex"]
    for refused in (moved, twin_moved):
        assert await provider.get_named_entities_for_record(refused) == [], "nothing was written for a record the fence refused"


async def _fenced_pair(provider: IGraphDBProvider, org_id: str, *entities: ResolvedEntity) -> tuple[str, str]:
    source, target = await _records(provider, org_id, 2)
    await _writer(provider).write(org_id, source, list(entities) or [_org(org_id, "Acme")])
    for key in (source, target):
        assert await provider.update_node(key, RECORDS, {"contentRev": "r1"})
    return source, target


async def test_a_mention_copy_that_loses_a_race_leaves_what_the_winner_wrote(graph, monkeypatch: pytest.MonkeyPatch) -> None:
    """Neo4j: the copy's transaction holds both records' locks, so a re-index of the source waits for its commit. ArangoDB: copy B is
    between its read and its write when copy A copies to the end and the source moves on; B creates nothing, finds the move and takes back
    only what it created, so A's mentions stay."""
    from app.modules.named_entities import graph_ops

    provider, org_id, backend = graph
    source, target = await _fenced_pair(provider, org_id)
    fence = CopyFence(target_rev="r1", source_rev="r1")
    real = graph_ops.NamedEntityGraph._execute
    once: list[int] = []
    waiting: list[asyncio.Task[Any]] = []

    async def hooked(self: Any, statement: str, binds: dict, transaction: str | None = None) -> Any:  # noqa: ANN401
        if statement not in (graph_ops.COPY_FENCED_AQL, graph_ops.COPY_FENCED_CYPHER) or once:
            return await real(self, statement, binds, transaction)
        once.append(1)
        if backend == "neo4j":
            rows = await real(self, statement, binds, transaction)  # the statement has taken the locks; the transaction is still open
            waiting.append(asyncio.create_task(provider.update_node(source, RECORDS, {"contentRev": "r2"})))
            await asyncio.sleep(1.5)
            assert not waiting[0].done(), "a re-index of the source waits for the commit of the copy that holds its lock"
            return rows
        assert await provider.copy_named_entity_mentions(source, target, fence=fence) >= 1, "copy A wins"
        assert await provider.update_node(source, RECORDS, {"contentRev": "r2"}), "and the source is indexed again"
        return await real(self, statement, binds, transaction)

    monkeypatch.setattr(graph_ops.NamedEntityGraph, "_execute", hooked)
    if backend == "neo4j":
        assert await provider.copy_named_entity_mentions(source, target, fence=fence) >= 1
        assert await waiting[0]
    else:
        with pytest.raises(CopyFenceError):
            await provider.copy_named_entity_mentions(source, target, fence=fence)
    assert once
    assert [row["name"] for row in await provider.get_named_entities_for_record(target)] == ["Acme"]


async def test_without_explicit_transactions_the_mention_copy_still_checks_and_writes_in_one_statement(graph, monkeypatch: pytest.MonkeyPatch) -> None:
    """``NEO4J_CREATE_TRANSACTIONS`` off: the source moves to another revision just before the copy's statement runs. The statement checks
    the revisions it writes under, so the copy raises and writes nothing."""
    from app.modules.named_entities import graph_ops

    provider, org_id, backend = graph
    if backend != "neo4j":
        return  # ArangoDB has no such setting: see the tests around it
    source, target = await _fenced_pair(provider, org_id)
    monkeypatch.setattr(provider, "opens_explicit_transaction", lambda *_a, **_k: False)
    real = graph_ops.NamedEntityGraph._execute
    moved: list[int] = []

    async def hooked(self: Any, statement: str, binds: dict, transaction: str | None = None) -> Any:  # noqa: ANN401
        if statement == graph_ops.COPY_FENCED_CYPHER and not moved:
            moved.append(1)
            assert await provider.update_node(source, RECORDS, {"contentRev": "r2"})
        return await real(self, statement, binds, transaction)

    monkeypatch.setattr(graph_ops.NamedEntityGraph, "_execute", hooked)
    with pytest.raises(CopyFenceError):
        await provider.copy_named_entity_mentions(source, target, fence=CopyFence(target_rev="r1", source_rev="r1"))
    assert moved and await provider.get_named_entities_for_record(target) == []


async def test_without_explicit_transactions_the_mention_copy_rechecks_before_it_writes_the_value_rows(graph, monkeypatch: pytest.MonkeyPatch) -> None:
    """``NEO4J_CREATE_TRANSACTIONS`` off: the edges are written (the source held the revision then) and the source moves on before the
    value rows are written. The revisions are read once more before them, so the copy raises and the target gets no value row of the
    source's newer content."""
    from app.modules.named_entities import graph_ops

    provider, org_id, backend = graph
    if backend != "neo4j":
        return  # ArangoDB has no such setting: see the tests around it
    source, target = await _fenced_pair(provider, org_id, _org(org_id, "Acme"), _quarter(org_id))
    graph_of_values = provider._named_entity_graph()
    assert await graph_of_values._execute(graph_ops.RECORD_VALUES_CYPHER, {"recordId": source}), "the source has value rows to copy"
    monkeypatch.setattr(provider, "opens_explicit_transaction", lambda *_a, **_k: False)
    real = graph_ops.NamedEntityGraph._execute
    moved: list[int] = []

    async def hooked(self: Any, statement: str, binds: dict, transaction: str | None = None) -> Any:  # noqa: ANN401
        rows = await real(self, statement, binds, transaction)
        if statement == graph_ops.COPY_FENCED_CYPHER and not moved:
            moved.append(1)  # the edges are written; now the source is indexed again
            assert await provider.update_node(source, RECORDS, {"contentRev": "r2"})
        return rows

    monkeypatch.setattr(graph_ops.NamedEntityGraph, "_execute", hooked)
    with pytest.raises(CopyFenceError):
        await provider.copy_named_entity_mentions(source, target, fence=CopyFence(target_rev="r1", source_rev="r1"))
    monkeypatch.undo()
    assert moved
    assert await graph_of_values._execute(graph_ops.RECORD_VALUES_CYPHER, {"recordId": target}) == [], "no value row was written"


async def test_a_mention_copy_whose_later_query_fails_leaves_no_edges_behind(graph, monkeypatch: pytest.MonkeyPatch) -> None:
    """The edges are written, then the read of the source's value rows raises (a store hiccup, not a refusal): the copy raises and the target
    has none of the edges (Neo4j rolls its transaction back; ArangoDB removes the edges it created)."""
    from app.modules.named_entities import graph_ops

    provider, org_id, _ = graph
    source, target = await _fenced_pair(provider, org_id)
    real = graph_ops.NamedEntityGraph._execute
    edges_written: list[int] = []

    async def hooked(self: Any, statement: str, binds: dict, transaction: str | None = None) -> Any:  # noqa: ANN401
        if statement in (graph_ops.COPY_FENCED_AQL, graph_ops.COPY_FENCED_CYPHER):
            edges_written.append(1)
        elif edges_written and statement in (graph_ops.RECORD_VALUES_AQL, graph_ops.RECORD_VALUES_CYPHER):
            raise ConnectionError("the store went away")
        return await real(self, statement, binds, transaction)

    monkeypatch.setattr(graph_ops.NamedEntityGraph, "_execute", hooked)
    with pytest.raises(ConnectionError):
        await provider.copy_named_entity_mentions(source, target, fence=CopyFence(target_rev="r1", source_rev="r1"))
    monkeypatch.undo()
    assert edges_written
    assert await provider.get_named_entities_for_record(target) == []


async def test_a_mention_copy_without_record_locks_takes_back_what_it_created_and_nothing_else(graph, monkeypatch: pytest.MonkeyPatch) -> None:
    """The source moves after the edges and before the value rows: the edges this copy created go, the value rows are not written at all
    (their statements check the revisions), the target's own value rows are all still there, and a mention the target's own next revision
    rewrote since is not the copy's to take back."""
    from app.modules.named_entities import graph_ops

    provider, org_id, backend = graph
    if backend != "arango":
        return  # the Neo4j copy holds locks instead: see the test above
    source, target = await _fenced_pair(provider, org_id, _org(org_id, "Acme"), _quarter(org_id))
    await _writer(provider).write(org_id, target, [_amount(org_id, "1250")])  # the target's own mention and value row
    fence = CopyFence(target_rev="r1", source_rev="r1")
    gnode = provider._named_entity_graph()
    own_values = await gnode._execute(graph_ops.RECORD_VALUES_AQL, {"recordId": target})
    own_entities = sorted(row["name"] for row in await provider.get_named_entities_for_record(target))
    assert own_values and own_entities
    real_values = graph_ops.NamedEntityGraph._copy_values

    async def move_before_values(self: Any, rows: Any, target_key: str, copied: int, transaction: str | None = None, fenced: Any = None) -> int:  # noqa: ANN401
        assert await provider.update_node(source, RECORDS, {"contentRev": "r2"})
        return await real_values(self, rows, target_key, copied, transaction, fenced)

    monkeypatch.setattr(graph_ops.NamedEntityGraph, "_copy_values", move_before_values)
    with pytest.raises(CopyFenceError):
        await provider.copy_named_entity_mentions(source, target, fence=fence)
    monkeypatch.undo()
    assert sorted(row["name"] for row in await provider.get_named_entities_for_record(target)) == own_entities, "the copy's own edges are taken back, the target's stay"
    assert await gnode._execute(graph_ops.RECORD_VALUES_AQL, {"recordId": target}) == own_values, "no value row was deleted or written"

    # the target's own next revision rewrites the mention after the copy wrote it
    assert await provider.update_node(source, RECORDS, {"contentRev": "r1"})
    real_check = graph_ops.NamedEntityGraph._fence_holds
    calls: list[int] = []

    async def rewrite_then_move(self: Any, source_key: str, target_key: str, fence_: CopyFence) -> bool:  # noqa: ANN401
        calls.append(1)
        if len(calls) == 2:  # after the edges, before the value rows
            await _writer(provider).write(org_id, target, [_org(org_id, "Acme")])
            assert await provider.update_node(target, RECORDS, {"contentRev": "r2"})
        return await real_check(self, source_key, target_key, fence_)

    monkeypatch.setattr(graph_ops.NamedEntityGraph, "_fence_holds", rewrite_then_move)
    with pytest.raises(CopyFenceError):
        await provider.copy_named_entity_mentions(source, target, fence=fence)
    assert "Acme" in [row["name"] for row in await provider.get_named_entities_for_record(target)], "the rewritten mention stays"


async def _value_keys(provider: IGraphDBProvider, backend: str, record_id: str) -> set[str]:
    from app.modules.named_entities import graph_ops

    statement = graph_ops.RECORD_VALUES_CYPHER if backend == "neo4j" else graph_ops.RECORD_VALUES_AQL
    rows = await provider._named_entity_graph()._execute(statement, {"recordId": record_id}) or []
    return {str(row.get("id") or row.get("_key")) for row in rows}


async def test_a_value_copy_that_a_newer_revision_of_the_target_overtakes_does_not_delete_the_rows_it_wrote(graph, monkeypatch: pytest.MonkeyPatch) -> None:
    """The target's own next revision writes its value rows (and moves the record to r2) while a copy read against r1 is between its
    edges and its value rows. Whatever the copy does, the newer revision's rows are all there afterwards: the copy's replace must not
    delete the rows it did not add. ArangoDB: the value statements check the revisions and write nothing (the copy raises). Neo4j: the
    copy holds the record's lock, so the newer write waits and lands after it."""
    from app.modules.named_entities import graph_ops

    provider, org_id, backend = graph
    source, target = await _fenced_pair(provider, org_id, _org(org_id, "Acme"), _quarter(org_id))
    await _writer(provider).write(org_id, target, [_amount(org_id, "1250")])          # the target's own r1 row
    real = graph_ops.NamedEntityGraph._copy_values
    newer: list[asyncio.Task[Any]] = []

    async def newer_revision() -> None:
        await _writer(provider).write(org_id, target, [_amount(org_id, "9999")])      # r2's row
        assert await provider.update_node(target, RECORDS, {"contentRev": "r2"})

    async def overtaken(self: Any, rows: Any, target_key: str, copied: int, transaction: str | None = None, fenced: Any = None) -> int:  # noqa: ANN401
        newer.append(asyncio.create_task(newer_revision()))
        await asyncio.sleep(1.5)                                                       # give a write that does not wait the time to land
        return await real(self, rows, target_key, copied, transaction, fenced)

    monkeypatch.setattr(graph_ops.NamedEntityGraph, "_copy_values", overtaken)
    with contextlib.suppress(CopyFenceError):
        await provider.copy_named_entity_mentions(source, target, fence=CopyFence(target_rev="r1", source_rev="r1"))
    await asyncio.wait_for(newer[0], 30)
    monkeypatch.undo()
    assert await provider.update_node(target, RECORDS, {"contentRev": "r2"})
    rows = await provider._named_entity_graph()._execute(
        graph_ops.RECORD_VALUES_CYPHER if backend == "neo4j" else graph_ops.RECORD_VALUES_AQL, {"recordId": target}) or []
    amounts = {str(row.get("entity", row).get("normKey")) for row in rows}
    assert any("9999" in a for a in amounts), f"the newer revision's value row is gone: {sorted(amounts)}"


async def test_copy_then_clear_then_orphan_cleanup(graph) -> None:
    provider, org_id, _ = graph
    source, target = await _records(provider, org_id, 2)
    writer = _writer(provider)
    await writer.write(org_id, source, [_org(org_id, "Acme"), _quarter(org_id)])

    copied = await provider.copy_named_entity_mentions(source, target)
    assert copied == 2
    assert await provider.copy_named_entity_mentions(source, target) == 2
    rows = await provider.get_named_entities_for_record(target)
    assert sorted(row["kind"] for row in rows) == ["date_range", "organization"]
    assert all(row.get("mentionCount") == 1 for row in rows)
    quarter = NamedEntityQuery(date_start_ms=_ms(2025, 8, 1), date_end_ms=_ms(2025, 8, 2))
    hits = await provider.get_records_for_named_entities(org_id, None, quarter)
    assert {hit["recordId"] for hit in hits["hits"]} == {source, target}

    await writer.clear_for_record(source)
    assert await provider.get_named_entities_for_record(source) == []
    assert await provider.delete_orphan_named_entities(org_id) == []

    await writer.clear_for_record(target)
    assert await provider.get_named_entities_for_record(target) == []
    removed = await provider.delete_orphan_named_entities(org_id)
    assert len(removed) == 1
    assert await provider.find_named_entities(org_id, "organization", ["acme"]) == []


# ---------------------------------------------------------------- one-way-door fixes

HOUR_MS = 3_600_000
GRACE_MS = 24 * HOUR_MS


def _email(org_id: str, address: str) -> ResolvedEntity:
    entity = NamedEntity(
        kind=EntityKind.EMAIL, display_name=address, norm_key=f"email:{address}",
        mentions=[Mention(block_index=0, char_start=0, char_end=len(address), surface=address, extractor="pattern")],
    )
    return ResolvedEntity(entity=entity, graph_key=named_entity_key(org_id, entity.kind.value, entity.norm_key))


async def _value_count(provider: IGraphDBProvider, backend: str, org_id: str) -> int:
    if backend == "neo4j":
        rows = await provider.execute_query(
            "MATCH (v:ValueMention {orgId: $org}) RETURN count(v) AS n", {"org": org_id},
        )
        return int(rows[0]["n"])
    rows = await provider.execute_query(
        f"FOR v IN {VALUES} FILTER v.orgId == @org COLLECT WITH COUNT INTO n RETURN n", {"org": org_id},
    )
    return int(rows[0])


async def _edge_count(provider: IGraphDBProvider, backend: str, org_id: str) -> int:
    if backend == "neo4j":
        rows = await provider.execute_query(
            "MATCH ()-[e:MENTIONS_ENTITY {orgId: $org}]->() RETURN count(e) AS n", {"org": org_id},
        )
        return int(rows[0]["n"])
    rows = await provider.execute_query(
        f"FOR e IN {EDGES} FILTER e.orgId == @org COLLECT WITH COUNT INTO n RETURN n", {"org": org_id},
    )
    return int(rows[0])


async def _node_count(provider: IGraphDBProvider, backend: str, org_id: str) -> int:
    if backend == "neo4j":
        rows = await provider.execute_query(
            "MATCH (n:NamedEntity {orgId: $org}) RETURN count(n) AS n", {"org": org_id},
        )
        return int(rows[0]["n"])
    rows = await provider.execute_query(
        f"FOR n IN {NODES} FILTER n.orgId == @org COLLECT WITH COUNT INTO c RETURN c", {"org": org_id},
    )
    return int(rows[0])


async def test_records_a_caller_cannot_read_change_neither_hits_nor_too_broad(graph) -> None:
    provider, org_id, _ = graph
    readable, *unreadable = await _records(provider, org_id, 4)
    writer = _writer(provider)
    for record in (readable, *unreadable):
        await writer.write(org_id, record, [_org(org_id, "Acme"), _amount(org_id, "1250")])

    acme_and_amount = NamedEntityQuery(name_prefix="acme", amount_min=1000, amount_max=2000)
    assert (await provider.get_records_for_named_entities(org_id, None, acme_and_amount, limit=2))["truncated"] is True
    within = await provider.get_records_for_named_entities(org_id, None, acme_and_amount, limit=2, within=[readable])
    assert within == {"hits": [{
        "recordId": readable, "virtualRecordId": f"v-{readable}", "connectorId": f"{org_id}-conn",
        # A listing orders and filters by these; no timestamp set falls back to 0.
        "recordType": "FILE", "sortTs": 0,
    }], "truncated": False}
    nothing_readable = await provider.get_records_for_named_entities(org_id, None, acme_and_amount, within=[f"{org_id}-none"])
    assert nothing_readable == {"hits": [], "truncated": False}


async def test_a_zero_modification_time_sorts_by_the_update_time_on_both_backends(graph) -> None:
    provider, org_id, _ = graph
    (record,) = await _records(provider, org_id, 1)
    await provider.batch_upsert_nodes([{
        "id": record, "orgId": org_id, "recordName": "Doc 0", "externalRecordId": record, "recordType": "MAIL",
        "origin": "CONNECTOR", "connectorId": f"{org_id}-conn", "virtualRecordId": f"v-{record}",
        "sourceLastModifiedTimestamp": 0, "updatedAtTimestamp": 5,
    }], RECORDS)
    await _writer(provider).write(org_id, record, [_amount(org_id, "1250")])

    found = await provider.get_records_for_named_entities(org_id, None, NamedEntityQuery(amount_min=1000, amount_max=2000))

    assert [(h["recordType"], h["sortTs"]) for h in found["hits"]] == [("MAIL", 5)]


async def test_values_in_records_name_only_the_matching_values_of_the_given_records(graph) -> None:
    provider, org_id, _ = graph
    first, second, other = await _records(provider, org_id, 3)
    writer = _writer(provider)
    await writer.write(org_id, first, [_amount(org_id, "1250"), _amount(org_id, "90")])
    await writer.write(org_id, second, [_amount(org_id, "1500")])
    await writer.write(org_id, other, [_amount(org_id, "1700")])
    over_1000 = NamedEntityQuery(amount_min=1000, amount_max=2000)

    found = await provider.get_named_entity_values_in_records(org_id, over_1000, [first, second])

    assert found == {first: ["USD 1250"], second: ["USD 1500"]}
    assert await provider.get_named_entity_values_in_records(org_id, NamedEntityQuery(name_prefix="acme"), [first]) == {}


async def test_value_rows_of_a_deleted_record_are_invisible_then_swept(graph) -> None:
    provider, org_id, backend = graph
    kept, deleted = await _records(provider, org_id, 2)
    writer = _writer(provider)
    for record in (kept, deleted):
        await writer.write(org_id, record, [_amount(org_id, "1250")])
    if backend == "neo4j":
        await provider.execute_query("MATCH (r:Record {id: $id}) DETACH DELETE r", {"id": deleted})
    else:
        await provider.execute_query(f"REMOVE @key IN {RECORDS}", {"key": deleted})

    usd = NamedEntityQuery(amount_min=1000, amount_max=2000, currency="USD")
    assert [hit["recordId"] for hit in (await provider.get_records_for_named_entities(org_id, None, usd))["hits"]] == [kept]
    result = await NamedEntitySweeper(provider, AsyncMock(), logger_=logger).sweep_org(org_id)
    assert result.values_removed == 1
    assert await _value_count(provider, backend, org_id) == 1


async def test_identity_and_edge_uniqueness_are_enforced_by_the_database(graph) -> None:
    provider, _, backend = graph
    if backend == "neo4j":
        rows = await provider.execute_query("SHOW CONSTRAINTS YIELD name RETURN name", {})
        assert "namedentity_id_unique" in {row["name"] for row in rows or []}
        rows = await provider.execute_query("SHOW INDEXES YIELD name RETURN name", {})
        assert "named_entity_org_orphaned" in {row["name"] for row in rows or []}
        return
    unique = [index for index in await provider.http_client.get_indexes(EDGES) if index.get("unique")]
    assert ["_from", "_to"] in [index["fields"] for index in unique]
    fields = [index["fields"] for index in await provider.http_client.get_indexes(NODES)]
    assert ["orgId", "orphanedAt"] in fields


async def _drop_unique_mention_index(provider: IGraphDBProvider) -> None:
    client = provider.http_client
    for index in await client.get_indexes(EDGES):
        if index.get("unique") and index["fields"] == ["_from", "_to"]:
            session = await client._get_session()
            async with session.delete(f"{client.base_url}/_db/{client.database}/_api/index/{index['id']}") as resp:
                assert resp.status == 200, await resp.text()


@pytest.mark.parametrize("graph", ["arango"], indirect=True)
async def test_existing_duplicate_edges_are_collapsed_so_the_unique_index_can_be_built(graph) -> None:
    provider, org_id, backend = graph
    from app.modules.named_entities.graph_ops import ensure_unique_mentions

    (record,) = await _records(provider, org_id, 1)
    entity = _org(org_id, "Acme")
    await provider.create_named_entities_if_absent([node_document(org_id, entity, get_epoch_timestamp_in_ms())])
    await _drop_unique_mention_index(provider)
    try:
        for stamp in (1, 3, 2):
            await provider.execute_query(
                f"INSERT {{ _from: @f, _to: @t, orgId: @org, createdAtTimestamp: 1, updatedAtTimestamp: @s, mentionCount: @s }} INTO {EDGES}",
                {"f": f"{RECORDS}/{record}", "t": f"{NODES}/{entity.graph_key}", "org": org_id, "s": stamp},
            )
        assert await _edge_count(provider, backend, org_id) == 3
        assert await ensure_unique_mentions(provider.http_client) is True
    finally:
        await ensure_unique_mentions(provider.http_client)
    assert await _edge_count(provider, backend, org_id) == 1
    rows = await provider.get_named_entities_for_record(record)
    assert [row["mentionCount"] for row in rows] == [3]


async def test_writing_one_record_concurrently_leaves_one_edge_per_entity(graph) -> None:
    provider, org_id, backend = graph
    (record,) = await _records(provider, org_id, 1)
    writer = _writer(provider)
    entities = [_org(org_id, "Acme"), _org(org_id, "Globex"), _quarter(org_id)]
    await asyncio.gather(*(
        writer.write(org_id, record, entities) for _ in range(4)
    ))
    assert await _edge_count(provider, backend, org_id) == 2
    assert await _node_count(provider, backend, org_id) == 2
    assert await _value_count(provider, backend, org_id) == 1
    assert await _record_untouched(provider, record)


async def test_a_popular_entity_written_by_many_records_at_once_stays_one_node(graph) -> None:
    provider, org_id, backend = graph
    records = await _records(provider, org_id, 50)
    writer = _writer(provider)
    await asyncio.gather(*(
        writer.write(org_id, record, [_org(org_id, "Acme"), _quarter(org_id)])
        for record in records
    ))
    # Acme is one shared node; the quarter is a row per record, so no record waits on another's.
    assert await _node_count(provider, backend, org_id) == 1
    assert await _edge_count(provider, backend, org_id) == 50
    assert await _value_count(provider, backend, org_id) == 50
    assert all([await _record_untouched(provider, record) for record in records])


async def test_copying_never_crosses_an_org_boundary(graph) -> None:
    provider, org_id, backend = graph
    other = f"{org_id}-other"
    (source,) = await _records(provider, org_id, 1)
    (foreign,) = await _records(provider, other, 1)
    try:
        await _writer(provider).write(org_id, source, [_org(org_id, "Acme")])
        await provider.copy_named_entity_mentions(source, foreign)
        assert await provider.get_named_entities_for_record(foreign) == []
    finally:
        await _cleanup(provider, other, backend)


async def test_reserved_schema_fields_are_accepted(graph) -> None:
    provider, org_id, backend = graph
    entity = _org(org_id, "Acme")
    await provider.create_named_entities_if_absent([node_document(org_id, entity, get_epoch_timestamp_in_ms())])
    assert await provider.mark_orphan_named_entities(org_id, 123) == 1
    if backend == "neo4j":
        await provider.execute_query(
            "MATCH (n:NamedEntity {id: $k}) SET n.mergedInto = 'survivor', n.keyScheme = 2", {"k": entity.graph_key},
        )
    else:
        await provider.execute_query(
            f"UPDATE @k WITH {{ mergedInto: 'survivor', keyScheme: 2 }} IN {NODES}", {"k": entity.graph_key},
        )
    (found,) = await provider.find_named_entities(org_id, "organization", ["acme"])
    assert (found["mergedInto"], found["keyScheme"], found["orphanedAt"]) == ("survivor", 2, 123)


@pytest.mark.parametrize("graph", ["arango"], indirect=True)
async def test_fields_a_later_release_adds_do_not_block_updates(graph) -> None:
    """After a rollback this build's schemas are reapplied; documents a newer build
    wrote with fields this build does not know must still take its updates."""
    provider, org_id, backend = graph
    (record,) = await _records(provider, org_id, 1)
    acme = _org(org_id, "Acme")
    await _writer(provider).write(org_id, record, [acme, _amount(org_id, "1250")])
    future = {"assertionId": "a-1", "confidence": 0.9, "validFrom": 1}
    edge_key = (await provider.execute_query(
        f"FOR e IN {EDGES} FILTER e._from == @from LIMIT 1 RETURN e._key", {"from": f"{RECORDS}/{record}"},
    ))[0]
    value_key = (await provider.execute_query(
        f"FOR v IN {VALUES} FILTER v.recordId == @record LIMIT 1 RETURN v._key", {"record": record},
    ))[0]
    for collection, key in ((NODES, acme.graph_key), (EDGES, edge_key), (VALUES, value_key)):
        await provider.execute_query(f"UPDATE @key WITH @future IN {collection}", {"key": key, "future": future})
        await provider.execute_query(
            f"UPDATE @key WITH {{ updatedAtTimestamp: 2 }} IN {collection}", {"key": key},
        )
    await _writer(provider).write(org_id, record, [acme, _amount(org_id, "1250")])


async def _merge(provider: IGraphDBProvider, backend: str, loser: str, winner: str) -> None:
    if backend == "neo4j":
        await provider.execute_query("MATCH (n:NamedEntity {id: $k}) SET n.mergedInto = $w", {"k": loser, "w": winner})
    else:
        await provider.execute_query(f"UPDATE @k WITH {{ mergedInto: @w }} IN {NODES}", {"k": loser, "w": winner})


async def _merged_chain(provider: IGraphDBProvider, backend: str, org_id: str) -> tuple[str, list[str], str]:
    """Acme Inc → Acme Corp → Acme, with only the last one mentioned, as after two merges."""
    (record,) = await _records(provider, org_id, 1)
    old, middle, survivor = (_org(org_id, name) for name in ("Acme Inc", "Acme Corp", "Acme"))
    now = get_epoch_timestamp_in_ms()
    await provider.create_named_entities_if_absent([node_document(org_id, item, now) for item in (old, middle)])
    await _writer(provider).write(org_id, record, [survivor])
    await _merge(provider, backend, old.graph_key, middle.graph_key)
    await _merge(provider, backend, middle.graph_key, survivor.graph_key)
    return record, [old.graph_key, middle.graph_key], survivor.graph_key


async def test_a_merged_id_still_finds_the_records_of_the_node_it_became(graph) -> None:
    provider, org_id, backend = graph
    record, (old, middle), survivor = await _merged_chain(provider, backend, org_id)
    redirects = await provider.resolve_named_entity_redirects(org_id, [old, middle, survivor])
    assert redirects == {old: survivor, middle: survivor, survivor: survivor}
    assert await provider.resolve_named_entity_redirects(f"{org_id}-other", [old]) == {old: old}
    result = await provider.get_records_for_named_entities(org_id, [old], NamedEntityQuery(), limit=10)
    assert [hit["recordId"] for hit in result["hits"]] == [record]


async def test_the_sweep_keeps_a_merged_node_so_its_redirect_survives(graph) -> None:
    provider, org_id, backend = graph
    _record, merged, survivor = await _merged_chain(provider, backend, org_id)
    clock = [1_000 * HOUR_MS]
    sweeper = _sweeper(provider, clock, AsyncMock())
    await sweeper.sweep_org(org_id)
    clock[0] += 2 * GRACE_MS
    assert (await sweeper.sweep_org(org_id)).deleted == 0
    assert await provider.resolve_named_entity_redirects(org_id, merged) == dict.fromkeys(merged, survivor)


@pytest.mark.parametrize("graph", ["neo4j"], indirect=True)
async def test_a_sweep_delete_waiting_on_a_writer_keeps_the_node_the_writer_linked(graph) -> None:
    """Neo4j: the delete matches the node as an orphan, then waits for the lock the
    writer's open transaction holds. Once the writer commits the link, the node has
    a mention and must stay, with its edge."""
    provider, org_id, backend = graph
    (record,) = await _records(provider, org_id, 1)
    acme = _org(org_id, "Acme")
    await provider.create_named_entities_if_absent([node_document(org_id, acme, 1)])
    assert await provider.mark_orphan_named_entities(org_id, 100) == 1

    async with provider.client.driver.session(database=provider.client.database) as session:
        tx = await session.begin_transaction()
        await tx.run(
            "MATCH (n:NamedEntity {id: $k}) SET n.orphanedAt = null "
            "WITH n MATCH (r:Record {id: $r}) MERGE (r)-[:MENTIONS_ENTITY {orgId: $org}]->(n)",
            {"k": acme.graph_key, "r": record, "org": org_id},
        )
        sweep = asyncio.create_task(
            provider.delete_orphan_named_entities(org_id, 10, marked_before_ms=200, entity_ids=[acme.graph_key]),
        )
        await asyncio.sleep(1.0)
        assert not sweep.done(), "the delete should be waiting on the writer's lock"
        await tx.commit()
        deleted = await asyncio.wait_for(sweep, timeout=30)

    assert deleted == []
    assert [row["name"] for row in await provider.get_named_entities_for_record(record)] == ["Acme"]
    (node,) = await provider.find_named_entities(org_id, "organization", ["acme"])
    assert "_sweepLock" not in node


@pytest.mark.parametrize("graph", ["neo4j"], indirect=True)
async def test_an_orphan_delete_keeps_an_alias_another_entity_still_uses(graph) -> None:
    provider, org_id, backend = graph
    (record,) = await _records(provider, org_id, 1)
    gone, kept = _org(org_id, "Acme Robotics"), _org(org_id, "Acme Foods")
    await provider.create_named_entities_if_absent([node_document(org_id, item, 1) for item in (gone, kept)])
    for item in (gone, kept):
        await provider.add_named_entity_aliases(org_id, "organization", item.graph_key, ["Acme"], ["acme"])
    await _writer(provider).write(org_id, record, [kept])

    assert await provider.delete_orphan_named_entities(org_id, 10) == [gone.graph_key]

    (found,) = await provider.find_named_entities(org_id, "organization", ["acme"])
    assert found["id"] == kept.graph_key


async def test_a_failed_persist_is_retried_with_a_growing_backoff(graph) -> None:
    provider, org_id, _backend = graph
    record = f"{org_id}-rec"
    assert await provider.schedule_named_entity_persist_retry(org_id, record, "DeadlockDetected") == 1
    assert await provider.get_due_named_entity_persist_retries(10) == []  # due a minute from now

    assert await provider.schedule_named_entity_persist_retry(org_id, record, "DeadlockDetected") == 2
    graph_ops = provider._named_entity_graph()
    later = get_epoch_timestamp_in_ms() + 10 * HOUR_MS
    (row,) = [r for r in await graph_ops.due_persist_retries(later, 50) if r["recordId"] == record]
    assert (row["orgId"], row["attempts"]) == (org_id, 2)
    assert row["dueAt"] - get_epoch_timestamp_in_ms() > 90_000  # doubled from the one-minute base

    assert await provider.clear_named_entity_persist_retry(record, row["dueAt"] - 1) is False
    assert await provider.clear_named_entity_persist_retry(record, row["dueAt"]) is True
    assert [r for r in await graph_ops.due_persist_retries(later, 50) if r["recordId"] == record] == []


async def _pending_retry(provider: IGraphDBProvider, org_id: str, record: str) -> int:
    await provider.schedule_named_entity_persist_retry(org_id, record, "DeadlockDetected")
    later = get_epoch_timestamp_in_ms() + 10 * HOUR_MS
    (row,) = [r for r in await provider._named_entity_graph().due_persist_retries(later, 50) if r["recordId"] == record]
    return row["dueAt"]


async def _names(provider: IGraphDBProvider, record: str) -> list[str]:
    return sorted(str(row.get("name")) for row in await provider.get_named_entities_for_record(record))


async def test_a_retry_rescheduled_after_its_marker_went_keeps_counting(graph) -> None:
    provider, org_id, _backend = graph
    record = f"{org_id}-rec"
    assert await provider.schedule_named_entity_persist_retry(org_id, record, "Boom", 5) == 6


async def test_a_retry_that_read_an_older_extraction_never_lands_over_a_newer_write(graph) -> None:
    """The retry read extraction A; a reindex then wrote B, which drops the retry in
    its own transaction. The retry's write of A must not commit."""
    from app.modules.named_entities.graph_writer import PersistRetrySupersededError

    provider, org_id, _backend = graph
    (record,) = await _records(provider, org_id, 1)
    due = await _pending_retry(provider, org_id, record)
    writer = _writer(provider)
    await writer.write(org_id, record, [_org(org_id, "Globex"), _amount(org_id, "2000")])

    with pytest.raises(PersistRetrySupersededError):
        await writer.write(org_id, record, [_org(org_id, "Acme"), _amount(org_id, "1250")], retry_due=due)

    assert await _names(provider, record) == ["Globex", "USD 2000"]


async def test_a_retry_that_is_still_pending_lands_and_ends(graph) -> None:
    provider, org_id, _backend = graph
    (record,) = await _records(provider, org_id, 1)
    due = await _pending_retry(provider, org_id, record)

    await _writer(provider).write(org_id, record, [_org(org_id, "Acme"), _amount(org_id, "1250")], retry_due=due)

    assert await _names(provider, record) == ["Acme", "USD 1250"]
    later = get_epoch_timestamp_in_ms() + 10 * HOUR_MS
    assert [r for r in await provider._named_entity_graph().due_persist_retries(later, 50) if r["recordId"] == record] == []


async def test_a_retry_rescheduled_after_it_was_read_does_not_land(graph) -> None:
    from app.modules.named_entities.graph_writer import PersistRetrySupersededError

    provider, org_id, _backend = graph
    (record,) = await _records(provider, org_id, 1)
    first = await _pending_retry(provider, org_id, record)
    await provider.schedule_named_entity_persist_retry(org_id, record, "DeadlockDetected")

    with pytest.raises(PersistRetrySupersededError):
        await _writer(provider).write(org_id, record, [_org(org_id, "Acme")], retry_due=first)
    assert await _names(provider, record) == []


async def _due(provider: IGraphDBProvider, record: str, *, reextract: bool, hours: int = 0) -> list[dict]:
    at = get_epoch_timestamp_in_ms() + hours * HOUR_MS
    rows = await provider._named_entity_graph().due_persist_retries(at, 50, reextract=reextract)
    return [row for row in rows if row["recordId"] == record]


async def test_a_reextraction_is_due_now_and_read_only_as_one(graph) -> None:
    provider, org_id, _backend = graph
    record = f"{org_id}-rec"
    await provider.schedule_named_entity_reextract(org_id, record)

    (row,) = await _due(provider, record, reextract=True)
    assert (row["orgId"], row["attempts"]) == (org_id, 0)
    # The persist-retry worker never takes it: it would only write the stored extraction again.
    assert await _due(provider, record, reextract=False, hours=10) == []


async def test_a_normal_write_drops_a_pending_reextraction(graph) -> None:
    provider, org_id, _backend = graph
    (record,) = await _records(provider, org_id, 1)
    await provider.schedule_named_entity_reextract(org_id, record)

    await _writer(provider).write(org_id, record, [_org(org_id, "Globex")])

    assert await _due(provider, record, reextract=True) == []


async def test_a_reextraction_lands_while_it_is_still_pending_and_ends(graph) -> None:
    provider, org_id, _backend = graph
    (record,) = await _records(provider, org_id, 1)
    await provider.schedule_named_entity_reextract(org_id, record)
    (row,) = await _due(provider, record, reextract=True)

    await _writer(provider).write(org_id, record, [_org(org_id, "Acme")], retry_due=row["dueAt"])

    assert await _names(provider, record) == ["Acme"]
    assert await _due(provider, record, reextract=True) == []


async def test_a_reextraction_queued_on_a_pending_retry_starts_its_own_count_and_is_due_now(graph) -> None:
    from app.modules.indexing.named_entity_completion import MAX_REEXTRACT_ATTEMPTS

    provider, org_id, _backend = graph
    record = f"{org_id}-rec"
    for _ in range(MAX_REEXTRACT_ATTEMPTS + 2):
        await provider.schedule_named_entity_persist_retry(org_id, record, "DeadlockDetected")

    await provider.schedule_named_entity_reextract(org_id, record)

    (row,) = await _due(provider, record, reextract=True)
    assert row["attempts"] == 0


async def test_a_reextraction_queued_again_keeps_its_failure_count(graph) -> None:
    provider, org_id, _backend = graph
    record = f"{org_id}-rec"
    await provider.schedule_named_entity_reextract(org_id, record)
    await provider.schedule_named_entity_persist_retry(org_id, record, "extract_failed")

    await provider.schedule_named_entity_reextract(org_id, record)

    (row,) = await _due(provider, record, reextract=True)
    assert row["attempts"] == 1


async def test_a_failed_reextraction_backs_off_and_stays_a_reextraction(graph) -> None:
    provider, org_id, _backend = graph
    record = f"{org_id}-rec"
    await provider.schedule_named_entity_reextract(org_id, record)

    assert await provider.schedule_named_entity_persist_retry(org_id, record, "extract_failed") == 1

    assert await _due(provider, record, reextract=True) == []  # backed off
    (row,) = await _due(provider, record, reextract=True, hours=10)
    assert row["attempts"] == 1
    assert await _due(provider, record, reextract=False, hours=10) == []


async def test_a_retry_that_deadlocks_after_its_claim_lands_on_the_next_attempt(graph, monkeypatch) -> None:
    """On Neo4j without explicit transactions the claim commits at once; on ArangoDB it
    rolls back with the failed attempt. Either way the next attempt must land."""
    from app.modules.named_entities import write_retry
    from app.modules.transformers.edge_reconciler import EdgeReconciler

    class _Deadlock(Exception):
        pass

    provider, org_id, _backend = graph
    (record,) = await _records(provider, org_id, 1)
    due = await _pending_retry(provider, org_id, record)
    real = EdgeReconciler.reconcile
    failures = [_Deadlock("DeadlockDetected")]

    async def reconcile_once_failing(self, *args, **kwargs) -> None:
        if failures:
            raise failures.pop()
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(EdgeReconciler, "reconcile", reconcile_once_failing)
    monkeypatch.setattr(write_retry, "_backoff", AsyncMock())
    monkeypatch.setattr(
        type(provider), "is_named_entity_write_retryable", lambda self, error: isinstance(error, _Deadlock),
    )

    await _writer(provider).write(org_id, record, [_org(org_id, "Acme"), _amount(org_id, "1250")], retry_due=due)

    assert await _names(provider, record) == ["Acme", "USD 1250"]
    later = get_epoch_timestamp_in_ms() + 10 * HOUR_MS
    assert [r for r in await provider._named_entity_graph().due_persist_retries(later, 50) if r["recordId"] == record] == []


def _sweeper(provider: IGraphDBProvider, clock: list[int], vectors) -> NamedEntitySweeper:
    return NamedEntitySweeper(
        provider, vectors, grace_ms=GRACE_MS, batch_size=50, now_ms=lambda: clock[0], logger_=logger,
    )


async def test_orphan_sweep_waits_out_the_grace_period_then_removes_node_and_vector(graph) -> None:
    provider, org_id, backend = graph
    gone, kept = await _records(provider, org_id, 2)
    writer = _writer(provider)
    await writer.write(org_id, gone, [_org(org_id, "Acme"), _email(org_id, "a@example.com")])
    await writer.write(org_id, kept, [_org(org_id, "Acme"), _org(org_id, "Globex")])
    await writer.clear_for_record(gone)
    vectors = AsyncMock()
    clock = [1_000 * HOUR_MS]
    sweeper = _sweeper(provider, clock, vectors)

    first = await sweeper.sweep_org(org_id)
    assert (first.marked, first.deleted) == (1, 0)
    assert await _node_count(provider, backend, org_id) == 3

    clock[0] += GRACE_MS - 1
    assert (await sweeper.sweep_org(org_id)).deleted == 0

    clock[0] += 2
    third = await sweeper.sweep_org(org_id)
    assert third.deleted == 1
    assert await provider.find_named_entities(org_id, "email", ["email:a@example.com"]) == []  # noqa: E501
    assert len(await provider.find_named_entities(org_id, "organization", ["acme"])) == 1
    assert sorted(row["name"] for row in await provider.get_named_entities_for_record(kept)) == ["Acme", "Globex"]
    (call,) = vectors.delete_entities.await_args_list
    assert call.args[:2] == (org_id, "named_entity")
    assert len(call.args[2]) == 1


async def test_a_node_relinked_during_the_grace_period_survives_the_sweep(graph) -> None:
    provider, org_id, backend = graph
    first, second = await _records(provider, org_id, 2)
    writer = _writer(provider)
    await writer.write(org_id, first, [_org(org_id, "Acme")])
    await writer.clear_for_record(first)
    clock = [1_000 * HOUR_MS]
    sweeper = _sweeper(provider, clock, AsyncMock())
    assert (await sweeper.sweep_org(org_id)).marked == 1

    await writer.write(org_id, second, [_org(org_id, "Acme")])
    clock[0] += 2 * GRACE_MS
    result = await sweeper.sweep_org(org_id)
    # The writer took the mark back itself when it claimed the node.
    assert (result.cleared, result.deleted) == (0, 0)
    assert len(await provider.find_named_entities(org_id, "organization", ["acme"])) == 1
    (found,) = await provider.find_named_entities(org_id, "organization", ["acme"])
    assert found.get("orphanedAt") is None


async def test_the_sweep_leaves_other_orgs_alone(graph) -> None:
    provider, org_id, backend = graph
    other = f"{org_id}-other"
    (mine,) = await _records(provider, org_id, 1)
    (theirs,) = await _records(provider, other, 1)
    try:
        for org, record in ((org_id, mine), (other, theirs)):
            writer = _writer(provider)
            await writer.write(org, record, [_org(org, "Acme")])
            await writer.clear_for_record(record)
        clock = [1_000 * HOUR_MS]
        sweeper = _sweeper(provider, clock, AsyncMock())
        await sweeper.sweep_org(org_id)
        clock[0] += 2 * GRACE_MS
        assert (await sweeper.sweep_org(org_id)).deleted == 1
        assert await _node_count(provider, backend, other) == 1
    finally:
        await _cleanup(provider, other, backend)


async def test_an_edge_left_pointing_at_a_deleted_node_is_removed(graph) -> None:
    provider, org_id, backend = graph
    (record,) = await _records(provider, org_id, 1)
    if backend == "neo4j":
        assert await provider.delete_dangling_named_entity_mentions(["missing"]) == 0
        return
    await provider.execute_query(
        f"INSERT {{ _from: @f, _to: @t, orgId: @org, createdAtTimestamp: 1, mentionCount: 1 }} INTO {EDGES}",
        {"f": f"{RECORDS}/{record}", "t": f"{NODES}/ghost", "org": org_id},
    )
    assert await provider.delete_dangling_named_entity_mentions(["ghost"]) == 1
    assert await _edge_count(provider, backend, org_id) == 0


async def test_an_edge_to_a_node_created_again_is_a_live_mention_and_stays(graph) -> None:
    provider, org_id, backend = graph
    (record,) = await _records(provider, org_id, 1)
    entity = _org(org_id, "Acme")
    await provider.create_named_entities_if_absent([node_document(org_id, entity, get_epoch_timestamp_in_ms())])
    assert await provider.delete_orphan_named_entities(org_id) == [entity.graph_key]
    await _writer(provider).write(org_id, record, [entity])

    assert await provider.delete_dangling_named_entity_mentions([entity.graph_key]) == 0
    assert [row["name"] for row in await provider.get_named_entities_for_record(record)] == ["Acme"]


async def test_claiming_a_marked_node_takes_it_out_of_the_sweep_before_it_is_linked(graph) -> None:
    provider, org_id, _ = graph
    entity = _org(org_id, "Acme")
    doc = node_document(org_id, entity, get_epoch_timestamp_in_ms())
    await provider.create_named_entities_if_absent([doc])
    assert await provider.mark_orphan_named_entities(org_id, 1) == 1

    await provider.create_named_entities_if_absent([doc])
    (found,) = await provider.find_named_entities(org_id, "organization", ["acme"])
    assert found.get("orphanedAt") is None
    assert await provider.delete_orphan_named_entities(org_id, marked_before_ms=10**15) == []


async def test_finding_orphans_deletes_nothing_and_the_delete_keeps_to_the_ids_found(graph) -> None:
    provider, org_id, backend = graph
    acme, globex = _org(org_id, "Acme"), _org(org_id, "Globex")
    now = get_epoch_timestamp_in_ms()
    await provider.create_named_entities_if_absent([node_document(org_id, e, now) for e in (acme, globex)])
    assert await provider.mark_orphan_named_entities(org_id, 1) == 2

    found = await provider.find_orphan_named_entities(org_id, marked_before_ms=1)
    assert sorted(found) == sorted([acme.graph_key, globex.graph_key])
    assert await _node_count(provider, backend, org_id) == 2
    assert await provider.delete_orphan_named_entities(
        org_id, marked_before_ms=1, entity_ids=[globex.graph_key]
    ) == [globex.graph_key]
    assert await provider.delete_orphan_named_entities(org_id, marked_before_ms=1, entity_ids=[]) == []
    assert await provider.find_orphan_named_entities(org_id, marked_before_ms=1) == [acme.graph_key]


async def test_without_a_vector_store_kinds_with_vector_points_are_kept(graph) -> None:
    provider, org_id, _ = graph
    acme, quarter = _org(org_id, "Acme"), _quarter(org_id)
    now = get_epoch_timestamp_in_ms()
    await provider.create_named_entities_if_absent([node_document(org_id, e, now) for e in (acme, quarter)])
    clock = [1_000 * HOUR_MS]
    sweeper = _sweeper(provider, clock, None)
    await sweeper.sweep_org(org_id)
    clock[0] += 2 * GRACE_MS

    assert (await sweeper.sweep_org(org_id)).deleted == 1
    assert await provider.find_named_entities(org_id, "date_range", [quarter.entity.norm_key]) == []
    assert await provider.find_orphan_named_entities(org_id, marked_before_ms=clock[0]) == [acme.graph_key]


async def test_a_node_linked_again_while_it_is_swept_keeps_its_edge(graph) -> None:
    provider, org_id, _ = graph
    gone, linking = await _records(provider, org_id, 2)
    writer = _writer(provider)
    acme, globex = _org(org_id, "Acme"), _org(org_id, "Globex")
    await writer.write(org_id, gone, [acme, globex])
    await writer.clear_for_record(gone)
    clock = [1_000 * HOUR_MS]
    vectors = AsyncMock()
    sweeper = _sweeper(provider, clock, vectors)
    await sweeper.sweep_org(org_id)
    clock[0] += 2 * GRACE_MS

    async def a_record_links_acme(*_args) -> None:
        await writer.write(org_id, linking, [acme])

    vectors.delete_entities.side_effect = a_record_links_acme
    result = await sweeper.sweep_org(org_id)

    assert (result.deleted, result.relinked) == (1, 1)
    assert [row["name"] for row in await provider.get_named_entities_for_record(linking)] == ["Acme"]
    assert await provider.find_named_entities(org_id, "organization", ["globex"]) == []


async def test_a_failed_vector_delete_leaves_the_node_for_the_next_sweep(graph) -> None:
    provider, org_id, backend = graph
    entity = _org(org_id, "Acme")
    await provider.create_named_entities_if_absent([node_document(org_id, entity, get_epoch_timestamp_in_ms())])
    clock = [1_000 * HOUR_MS]
    vectors = AsyncMock()
    sweeper = _sweeper(provider, clock, vectors)
    await sweeper.sweep_org(org_id)
    clock[0] += 2 * GRACE_MS

    vectors.delete_entities.side_effect = RuntimeError("vector store down")
    result = await sweeper.sweep_org(org_id)
    assert (result.deleted, result.vector_failed) == (0, True)
    assert await _node_count(provider, backend, org_id) == 1

    vectors.delete_entities.side_effect = None
    assert (await sweeper.sweep_org(org_id)).deleted == 1
    assert await _node_count(provider, backend, org_id) == 0


async def _dangling_count(provider: IGraphDBProvider, backend: str, org_id: str) -> int:
    if backend == "neo4j":
        return 0
    rows = await provider.execute_query(
        f"FOR e IN {EDGES} FILTER e.orgId == @org AND DOCUMENT(e._to) == null COLLECT WITH COUNT INTO n RETURN n",
        {"org": org_id},
    )
    return int(rows[0])


async def test_sweeps_racing_writers_never_lose_a_mention(graph) -> None:
    """Writers keep linking and unlinking two entities while sweeps with a short
    grace period delete them whenever they fall idle."""
    provider, org_id, backend = graph
    records = await _records(provider, org_id, 8)
    writer = _writer(provider)
    entities = [_org(org_id, "Acme"), _org(org_id, "Globex")]
    sweeper = NamedEntitySweeper(provider, AsyncMock(), grace_ms=300, batch_size=50, logger_=logger)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 4
    deleted = 0

    async def sweep_until_done() -> None:
        nonlocal deleted
        while loop.time() < deadline:
            deleted += (await sweeper.sweep_org(org_id)).deleted
            await asyncio.sleep(0.05)

    async def churn(index: int, record: str) -> None:
        turn = index
        while loop.time() < deadline:
            if turn % 2:
                await writer.clear_for_record(record)
                await asyncio.sleep(0.4)
            else:
                await writer.write(org_id, record, entities)
            turn += 1

    await asyncio.gather(sweep_until_done(), sweep_until_done(), *(churn(i, r) for i, r in enumerate(records)))
    await asyncio.gather(*(
        writer.write(org_id, record, entities) for record in records
    ))

    # How many deletes land depends on timing; the interleaving that matters is
    # pinned by test_a_sweep_delete_waiting_on_a_writer_keeps_the_node_the_writer_linked.
    logger.info("racing sweeps deleted %d nodes", deleted)
    for record in records:
        rows = await provider.get_named_entities_for_record(record)
        assert sorted(row["name"] for row in rows) == ["Acme", "Globex"], record
    assert await _edge_count(provider, backend, org_id) == 2 * len(records)
    assert await _dangling_count(provider, backend, org_id) == 0
    assert await _node_count(provider, backend, org_id) == 2


async def test_orphan_delete_without_a_cutoff_still_removes_unmarked_orphans(graph) -> None:
    provider, org_id, backend = graph
    entity = _org(org_id, "Acme")
    await provider.create_named_entities_if_absent([node_document(org_id, entity, get_epoch_timestamp_in_ms())])
    assert await provider.delete_orphan_named_entities(org_id, marked_before_ms=1) == []
    assert await provider.delete_orphan_named_entities(org_id) == [entity.graph_key]


@pytest.mark.parametrize("graph", ["arango"], indirect=True)
async def test_records_this_release_writes_stay_updatable_under_the_previous_schema(graph) -> None:
    """The rollback contract. An older build reapplies its strict records schema on
    start; every record this release linked, cleared or copied must still take that
    build's updates. A record carrying the entity-extraction fields would not, which is
    why their writer ships a release after the schema."""
    provider, org_id, backend = graph
    import copy

    from app.schema.arango.documents import record_schema

    previous = copy.deepcopy(record_schema)
    for name in RECORD_ENTITY_FIELDS:
        previous["rule"]["properties"].pop(name)
    written, cleared, copied, stamped = await _records(provider, org_id, 4)
    writer = _writer(provider)
    await writer.write(org_id, written, [_org(org_id, "Acme")])
    await writer.write(org_id, cleared, [_org(org_id, "Acme")])
    await writer.clear_for_record(cleared)
    await provider.copy_named_entity_mentions(written, copied)
    assert await provider.update_node(stamped, RECORDS, {"entityExtractionStatus": "COMPLETED"})
    client = provider.http_client
    assert await client.update_collection_schema(RECORDS, previous)
    try:
        for record in (written, cleared, copied):
            assert await provider.update_node(record, RECORDS, {"recordName": "renamed"}), record
        with pytest.raises(Exception, match="schema|validation|1620"):
            await provider.update_node(stamped, RECORDS, {"recordName": "renamed"})
    finally:
        assert await client.update_collection_schema(RECORDS, record_schema)


def _named(org_id: str, kind: EntityKind, key: str, display: str, block: int = 0) -> ResolvedEntity:
    mention = Mention(block_index=block, char_start=0, char_end=len(display), surface=display, extractor="agent")
    entity = NamedEntity(kind=kind, display_name=display, norm_key=key, mentions=[mention])
    return ResolvedEntity(entity=entity, graph_key=named_entity_key(org_id, kind.value, key))


async def test_entities_are_read_by_id_within_their_org_only(graph) -> None:
    provider, org_id, _ = graph
    (record,) = await _records(provider, org_id, 1)
    acme = _named(org_id, EntityKind.ORGANIZATION, "name:organization:acme", "Acme")
    sam = _named(org_id, EntityKind.PERSON, "name:person:sam lee", "Sam Lee")
    await _writer(provider).write(org_id, record, [acme, sam])

    rows = await provider.get_named_entities_by_ids(org_id, [acme.graph_key, sam.graph_key, "missing"])
    assert sorted((row["id"], row["kind"], row["name"], row["normKey"]) for row in rows) == sorted([
        (acme.graph_key, "organization", "Acme", "name:organization:acme"),
        (sam.graph_key, "person", "Sam Lee", "name:person:sam lee"),
    ])
    assert await provider.get_named_entities_by_ids(f"{org_id}-other", [acme.graph_key]) == []
    assert await provider.get_named_entities_by_ids(org_id, []) == []


async def test_a_key_prefix_matches_whole_words_of_one_kind_and_is_bounded(graph) -> None:
    provider, org_id, _ = graph
    (record,) = await _records(provider, org_id, 1)
    await _writer(provider).write(org_id, record, [
        _named(org_id, EntityKind.PERSON, "name:person:sam", "Sam"),
        _named(org_id, EntityKind.PERSON, "name:person:sam lee", "Sam Lee"),
        _named(org_id, EntityKind.PERSON, "name:person:sam park", "Sam Park"),
        _named(org_id, EntityKind.PERSON, "name:person:samantha", "Samantha"),
        _named(org_id, EntityKind.ORGANIZATION, "name:organization:sam co", "Sam Co"),
    ])

    rows = await provider.find_named_entities_by_key_prefix(org_id, [("person", "name:person:sam")], limit=10)
    assert sorted(row["normKey"] for row in rows) == ["name:person:sam lee", "name:person:sam park"]
    assert {row["key"] for row in rows} == {"name:person:sam"}
    bounded = await provider.find_named_entities_by_key_prefix(org_id, [("person", "name:person:sam")], limit=1)
    assert len(bounded) == 1
    both = await provider.find_named_entities_by_key_prefix(
        org_id, [("person", "name:person:sam"), ("organization", "name:organization:sam")], limit=1,
    )
    assert sorted(row["kind"] for row in both) == ["organization", "person"]
    assert await provider.find_named_entities_by_key_prefix(f"{org_id}-other", [("person", "name:person:sam")]) == []


@pytest.mark.parametrize("graph", ["arango"], indirect=True)
async def test_a_key_prefix_reads_through_the_kind_and_key_index(graph) -> None:
    provider, org_id, backend = graph
    from app.modules.named_entities.graph_ops import _AQL_BIND, KEY_PREFIX_AQL

    client = provider.http_client
    session = await client._get_session()
    binds = {"orgId": org_id, "limit": 21, "prefixes": [
        {"kind": "person", "key": "name:person:sam", "low": "name:person:sam ", "high": "name:person:sam ￿"},
    ]}
    binds = {name: value for name, value in binds.items() if name in set(_AQL_BIND.findall(KEY_PREFIX_AQL))}
    async with session.post(
        f"{client.base_url}/_db/{client.database}/_api/explain", json={"query": KEY_PREFIX_AQL, "bindVars": binds},
    ) as resp:
        nodes = (await resp.json())["plan"]["nodes"]
    assert [node["type"] for node in nodes if node.get("collection") == NODES] == ["IndexNode"]


async def test_mentions_in_records_are_the_named_records_edges_only(graph) -> None:
    provider, org_id, _ = graph
    first, second = await _records(provider, org_id, 2)
    acme = _named(org_id, EntityKind.ORGANIZATION, "name:organization:acme", "Acme", block=3)
    globex = _named(org_id, EntityKind.ORGANIZATION, "name:organization:globex", "Globex", block=4)
    initech = _named(org_id, EntityKind.ORGANIZATION, "name:organization:initech", "Initech", block=9)
    writer = _writer(provider)
    await writer.write(org_id, first, [acme, globex, initech])
    await writer.write(org_id, second, [acme, globex])

    rows = await provider.get_named_entity_mentions_in_records(org_id, [acme.graph_key, globex.graph_key], [first])
    assert sorted((row["recordId"], row["entityId"], tuple(row["blockIndexes"])) for row in rows) == sorted([
        (first, acme.graph_key, (3,)),
        (first, globex.graph_key, (4,)),
    ])
    assert all(row["extractedNames"] and row["mentionCount"] == 1 for row in rows)
    assert await provider.get_named_entity_mentions_in_records(f"{org_id}-other", [acme.graph_key], [first]) == []
    assert await provider.get_named_entity_mentions_in_records(org_id, [], [first]) == []


async def test_a_named_entity_is_reached_by_the_connectors_and_groups_of_the_live_records_that_mention_it(graph) -> None:
    """Connector cleanup asks this before deleting a named point that looks exclusive to the
    deleted connector; a named entity left out read as reached by nothing."""
    provider, org_id, _ = graph
    now = get_epoch_timestamp_in_ms()
    rows = [("a", "c2", "g1", False), ("b", "c1", None, False), ("trashed", "c9", "g9", True)]
    await provider.batch_upsert_nodes([
        {
            "id": f"{org_id}-{key}", "orgId": org_id, "recordName": key, "externalRecordId": f"{org_id}-{key}",
            "recordType": "FILE", "origin": "CONNECTOR", "connectorId": connector, "virtualRecordId": f"v-{key}",
            "createdAtTimestamp": now, "isDeleted": trashed, **({"recordGroupId": group} if group else {}),
        }
        for key, connector, group, trashed in rows
    ], RECORDS)
    acme, lonely = _org(org_id, "Acme"), _org(org_id, "Lonely")
    writer = _writer(provider)
    for key in ("a", "b"):
        await writer.write(org_id, f"{org_id}-{key}", [acme])
    await writer.write(org_id, f"{org_id}-trashed", [acme, lonely])

    refs = [{"id": key, "type": "named_entity"} for key in (acme.graph_key, lonely.graph_key, "missing")]
    got = await provider.get_taxonomy_entity_membership(refs, org_id)

    assert {key: (sorted(m["connectorIds"]), sorted(m["recordGroupIds"])) for key, m in got.items()} == {
        ("named_entity", acme.graph_key): (["c1", "c2"], ["g1"]),
        ("named_entity", lonely.graph_key): ([], []),
        ("named_entity", "missing"): ([], []),
    }
    assert await provider.get_taxonomy_entity_membership(refs, f"{org_id}-other") == {
        ("named_entity", key): {"connectorIds": [], "recordGroupIds": []}
        for key in (acme.graph_key, lonely.graph_key, "missing")
    }


async def test_mentions_from_records_list_every_live_entity_of_only_those_records(graph) -> None:
    """The co-mention tool counts over these rows, so they must come only from the
    records passed, from this org, and never from a merged node."""
    provider, org_id, backend = graph
    first, second, other = await _records(provider, org_id, 3)
    writer = _writer(provider)
    acme, globex, initech = _org(org_id, "Acme"), _org(org_id, "Globex"), _org(org_id, "Initech")
    await writer.write(org_id, first, [acme, globex])
    await writer.write(org_id, second, [acme, initech])
    await writer.write(org_id, other, [globex])

    rows = await provider.get_named_entity_mentions_from_records(org_id, [first, second])
    seen = {(row["recordId"], row["entityId"], row["kind"]) for row in rows}
    assert seen == {
        (first, acme.graph_key, "organization"), (first, globex.graph_key, "organization"),
        (second, acme.graph_key, "organization"), (second, initech.graph_key, "organization"),
    }
    assert all(row["extractedNames"] for row in rows)
    assert await provider.get_named_entity_mentions_from_records(f"{org_id}-other", [first, second]) == []
    assert await provider.get_named_entity_mentions_from_records(org_id, []) == []

    await _merge(provider, backend, initech.graph_key, acme.graph_key)
    rows = await provider.get_named_entity_mentions_from_records(org_id, [second])
    assert {row["entityId"] for row in rows} == {acme.graph_key}


async def test_an_entity_with_a_value_kind_finds_the_records_that_have_both(graph) -> None:
    """entity_ids with kinds=["currency"] matched nothing: the value kind made the entity part empty."""
    provider, org_id, _ = graph
    both, entity_only, amount_only = await _records(provider, org_id, 3)
    writer = _writer(provider)
    acme = _org(org_id, "Acme")
    await writer.write(org_id, both, [acme, _amount(org_id, "1250")])
    await writer.write(org_id, entity_only, [acme])
    await writer.write(org_id, amount_only, [_amount(org_id, "900")])

    hits = await provider.get_records_for_named_entities(org_id, [acme.graph_key], NamedEntityQuery(kinds=["currency"]))
    assert {hit["recordId"] for hit in hits["hits"]} == {both}


async def test_records_stating_a_date_inside_a_window_are_told_from_wider_ranges(graph) -> None:
    provider, org_id, _ = graph
    quarter_only, with_day = await _records(provider, org_id, 2)
    writer = _writer(provider)
    day = NamedEntity(
        kind=EntityKind.DATE, display_name="Aug 5, 2025", norm_key="2025-08-05",
        value=DateRangeValue(start_ms=_ms(2025, 8, 5), end_ms=_ms(2025, 8, 6), granularity="day", timex="2025-08-05"),
        mentions=[_mention("Aug 5, 2025")],
    )
    await writer.write(org_id, quarter_only, [_quarter(org_id)])
    await writer.write(org_id, with_day, [
        _quarter(org_id), ResolvedEntity(entity=day, graph_key=named_entity_key(org_id, "date", "2025-08-05")),
    ])

    day_ms = _ms(2025, 8, 6) - _ms(2025, 8, 5)
    quarter_ms = _ms(2025, 10, 1) - _ms(2025, 7, 1)
    spans = await provider.get_named_entity_date_spans(
        org_id, [quarter_only, with_day, f"{org_id}-missing"], _ms(2025, 8, 5), _ms(2025, 8, 6),
    )
    # The quarter covers the day but does not name it; the record naming the day does.
    assert spans == {quarter_only: (False, quarter_ms), with_day: (True, day_ms)}
    # A day asked with its end written as the last millisecond still counts the whole-day value.
    last_ms = await provider.get_named_entity_date_spans(
        org_id, [quarter_only, with_day], _ms(2025, 8, 5), _ms(2025, 8, 6) - 1,
    )
    assert last_ms[with_day] == (True, day_ms)
    whole_quarter = await provider.get_named_entity_date_spans(
        org_id, [quarter_only, with_day], _ms(2025, 7, 1), _ms(2025, 10, 1),
    )
    assert {record for record, (named, _) in whole_quarter.items() if named} == {quarter_only, with_day}
    assert await provider.get_named_entity_date_spans(f"{org_id}-other", [with_day], _ms(2025, 8, 5), _ms(2025, 8, 6)) == {}


async def test_a_duration_is_a_quantity_of_time_in_seconds(graph) -> None:
    """"Latency above 200 ms" could never match: durations had no siValue or dimension."""
    provider, org_id, _ = graph
    fast, slow, months = await _records(provider, org_id, 3)
    writer = _writer(provider)
    await writer.write(org_id, fast, [_duration(org_id, "200 ms")])
    await writer.write(org_id, slow, [_duration(org_id, "4 hours")])
    # Months have no fixed length in seconds: never matched.
    await writer.write(org_id, months, [_duration(org_id, "3 months")])

    async def found(**query: object) -> set[str]:
        hits = await provider.get_records_for_named_entities(org_id, None, NamedEntityQuery(**query))
        return {hit["recordId"] for hit in hits["hits"]}

    assert await found(quantity_min=0.1, quantity_max=1e18, dimension="time") == {fast, slow}
    assert await found(quantity_min=3600, quantity_max=1e18, dimension="time") == {slow}
    assert await found(quantity_min=-1e18, quantity_max=1, dimension="time") == {fast}
    assert await found(quantity_min=0.1, quantity_max=1e18, dimension="length") == set()
    assert await found(kinds=["duration"], quantity_min=3600, quantity_max=1e18, dimension="time") == {slow}
    shown = await provider.get_named_entity_values_in_records(
        org_id, NamedEntityQuery(quantity_min=0.1, quantity_max=1e18, dimension="time"), [fast, slow],
    )
    assert shown == {fast: ["200 ms"], slow: ["4 hours"]}
