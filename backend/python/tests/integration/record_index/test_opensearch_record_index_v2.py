"""The record index's fenced writer of document v2 on a real OpenSearch: the shared conformance cases, seeded random
schedules, and concurrent page writers.

Run: OPENSEARCH_HOST=127.0.0.1 OPENSEARCH_PORT=<port> pytest tests/integration/record_index/test_opensearch_record_index_v2.py -m integration
"""
from __future__ import annotations

import asyncio
import random
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.services.vector_db.opensearch import record_index as os_index
from app.services.vector_db.record_index import (
    ATTRIBUTE_PART_FIELDS,
    stale_marker_scope,
)
from tests.integration.record_index.interleavings import interleavings
from tests.integration.record_index.random_schedules import (
    run_random_schedules,
    schedule_seeds,
)
from tests.integration.record_index.store_cases import store_cases
from tests.integration.vector_db.conftest import (
    opensearch_service,  # noqa: F401  (fixture)
)
from tests.unit.modules.record_index.conformance import Case, conformance_cases, doc

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from opensearchpy import AsyncOpenSearch

    from app.services.vector_db.opensearch.opensearch import OpenSearchService
    from app.services.vector_db.record_index import FencedWriteOutcome, IndexWriterV2

#: How often a schedule writes a document this store answers unproven (contended past ``OS_RETRY_ON_CONFLICT``). The
#: projector writes such a page again on every run, without a limit; the test has one, so a write never proven fails.
WRITE_TRIES = 20

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900), pytest.mark.asyncio(loop_scope="module")]


async def write_scope(writer: IndexWriterV2, org_id: str, record_ids: Sequence[str], payload: Mapping[str, Any]) -> None:
    """A scope writer's write: scope fields only, by a partial update of existing documents."""
    if set(payload) & set(ATTRIBUTE_PART_FIELDS):
        raise ValueError("a scope write names an attribute field")
    actions: list[dict[str, Any]] = []
    for rid in record_ids:
        actions += [{"update": {"_index": os_index.INDEX, "_id": os_index.doc_id(org_id, rid), "retry_on_conflict": 5}},
                    {"doc": dict(payload)}]
    await writer._client().bulk(body=actions, refresh=False)


@pytest.fixture(scope="module")
async def writer(opensearch_service: OpenSearchService) -> IndexWriterV2:  # noqa: F811
    w = opensearch_service.record_index_writer()
    assert (await w.ensure_collection()).ok
    return w


@pytest.mark.parametrize("case", conformance_cases(), ids=lambda c: c.__name__)
async def test_conformance(case: Case, writer: IndexWriterV2) -> None:
    await case(writer, write_scope)


@pytest.mark.parametrize("case", interleavings(), ids=lambda c: c.__name__)
async def test_interleaving(case, writer: IndexWriterV2) -> None:
    await case(writer, write_scope)


@pytest.mark.parametrize("case", store_cases(), ids=lambda c: c.__name__)
async def test_store_case(case, writer: IndexWriterV2) -> None:
    await case(writer, write_scope)


@pytest.mark.timeout(5400)
async def test_random_schedules_end_with_no_violation(writer: IndexWriterV2) -> None:
    assert await run_random_schedules(writer, write_scope, seeds=schedule_seeds(), tries=WRITE_TRIES) == []


async def test_the_index_has_one_shard_and_maps_the_fence_as_a_long(writer: IndexWriterV2) -> None:
    client = writer._client()
    settings = await client.indices.get_settings(index=os_index.INDEX)
    assert next(iter(settings.values()))["settings"]["index"]["number_of_shards"] == "1"
    mapping = await client.indices.get_mapping(index=os_index.INDEX)
    props = next(iter(mapping.values()))["mappings"]["properties"]
    assert props["fence"]["type"] == "long" and props["attr_kw"]["type"] == "keyword"
    assert (await writer.ensure_collection()).ok, "a second start finds its own index"


async def test_an_index_of_that_name_with_a_text_fence_is_refused_without_raising(opensearch_service: OpenSearchService,  # noqa: F811
                                                                                   monkeypatch) -> None:
    name = f"record_index_v2_probe_{uuid.uuid4().hex[:6]}"
    client = opensearch_service.client
    await client.indices.create(index=name, body={"mappings": {"properties": {"fence": {"type": "text"}}}})
    try:
        monkeypatch.setattr(os_index, "INDEX", name)
        check = await opensearch_service.record_index_writer().ensure_collection()
        assert not check.ok and check.reason == "mapping"
    finally:
        await client.indices.delete(index=name)


async def test_an_index_never_created_holds_nothing_and_its_purge_removes_nothing(opensearch_service: OpenSearchService,  # noqa: F811
                                                                                 monkeypatch) -> None:
    """Org erase reaches the writer whether or not the projector ever created the index."""
    monkeypatch.setattr(os_index, "INDEX", f"record_index_v2_absent_{uuid.uuid4().hex[:6]}")
    writer = opensearch_service.record_index_writer()
    assert await writer.purge("o1", None) == 0 and await writer.purge("o1", "c1") == 0
    assert await writer.collect_tombstones("o1", "c1", deleted_before_ms=1, limit=10) == 0
    assert not await writer.holds_any("o1", None) and await writer.versions("o1", "c1", after=None, limit=10) == []


async def test_a_fence_at_the_top_of_the_range_is_compared_as_a_long(writer: IndexWriterV2) -> None:
    """2**63 - 1 and 2**63 - 2 differ only past a double's precision: a comparison as double would call them equal."""
    org = uuid.uuid4().hex[:24]
    top = (2**63 - 1) >> 32
    await writer.upsert_attributes_fenced([doc(org, "r1", rev=(1 << 32) - 3, epoch=top - 1, kw=["a=1"])],
                                          insert_scope=stale_marker_scope)
    newer = await writer.upsert_attributes_fenced([doc(org, "r1", rev=(1 << 32) - 2, epoch=top - 1, kw=["a=2"])],
                                                  insert_scope=stale_marker_scope)
    assert newer.written == {"r1"}
    older = await writer.upsert_attributes_fenced([doc(org, "r1", rev=(1 << 32) - 3, epoch=top - 1, kw=["a=3"])],
                                                  insert_scope=stale_marker_scope)
    assert older.superseded == {"r1"} and (await writer.read(org, ["r1"]))["r1"]["attr_kw"] == ["a=2"]


async def test_pages_written_by_sixteen_writers_at_once_lose_no_update(writer: IndexWriterV2) -> None:
    org, rng = uuid.uuid4().hex[:24], random.Random(5)
    ids = [f"r{i:03d}" for i in range(200)]
    pages = [[doc(org, rid, rev=(rev := rng.randint(1, 50)), kw=[f"rev={rev}"]) for rid in rng.sample(ids, 100)] for _ in range(64)]
    best: dict[str, int] = {}
    for page in pages:
        for d in page:
            best[d.record_id] = max(best.get(d.record_id, 0), d.fence)
    sem = asyncio.Semaphore(16)

    async def one(page: list) -> FencedWriteOutcome:
        # As the projector does: an update still contended after its retries comes back unproven and is written again.
        while page:
            async with sem:
                out = await writer.upsert_attributes_fenced(page, insert_scope=stale_marker_scope)
            page = [d for d in page if d.record_id in out.unproven]
        return out

    await asyncio.gather(*(one(p) for p in pages))
    stored = await writer.read(org, list(best))
    assert {rid: s["fence"] for rid, s in stored.items()} == best
    assert all(s["attr_kw"] == [f"rev={s['attrRev']}"] for s in stored.values())


class _RacedDeletes:
    """The real client, except that the first ``races`` deletes by query are slowed so documents are rewritten after the
    delete's snapshot: those deletes meet version conflicts, as a purge does while another process writes."""

    def __init__(self, client: AsyncOpenSearch, writer: IndexWriterV2, org: str, ids: Sequence[str], races: int) -> None:
        self._client, self._writer, self._org, self._ids, self.races = client, writer, org, list(ids), races
        self.answers: list[dict[str, Any]] = []

    def __getattr__(self, name: str) -> object:
        return getattr(self._client, name)

    async def delete_by_query(self, **kwargs: object) -> dict[str, Any]:
        if self.races <= 0:
            done = await self._client.delete_by_query(**kwargs)
            self.answers.append(done)
            return done
        self.races -= 1
        kwargs = kwargs | {"wait_for_completion": False, "scroll_size": 10, "requests_per_second": 1}
        task = (await self._client.delete_by_query(**kwargs))["task"]
        await self._until_first_batch(task)
        # Rewrite every document after the snapshot (with a new value each time: an unchanged one is a no-op that keeps the
        # version): all but the first batch are now newer than what the delete saw.
        await self._client.bulk(body=[x for rid in self._ids for x in (
            {"update": {"_index": os_index.INDEX, "_id": os_index.doc_id(self._org, rid)}}, {"doc": {"scopeToken": f"raced-{self.races}"}})])
        await self._client.delete_by_query_rethrottle(task_id=task, requests_per_second=-1)
        got = await self._client.tasks.get(task_id=task, wait_for_completion=True, request_timeout=180)
        done = got["response"]
        self.answers.append(done)
        return done


    async def _until_first_batch(self, task: str, timeout_s: float = 30.0) -> None:
        """Return once the delete has run its first batch: only then is its snapshot taken, so the rewrite lands after it.
        A task id alone says the request was accepted, not that the snapshot exists."""
        deadline = asyncio.get_running_loop().time() + timeout_s
        while True:
            got = await self._client.tasks.get(task_id=task)
            if got.get("completed") or int(got["task"]["status"].get("batches", 0)) >= 1:
                return
            assert asyncio.get_running_loop().time() < deadline, "the delete never ran its first batch"
            await asyncio.sleep(0.05)


async def _raced_writer(writer: IndexWriterV2, races: int) -> tuple[IndexWriterV2, _RacedDeletes, str, list[str]]:
    org, ids = uuid.uuid4().hex[:24], [f"r{i:03d}" for i in range(60)]
    await writer.upsert_attributes_fenced([doc(org, rid, rev=1) for rid in ids], insert_scope=stale_marker_scope)
    raced = _RacedDeletes(writer._client(), writer, org, ids, races)
    return os_index.OpenSearchRecordIndexWriter(lambda: raced), raced, org, ids


async def test_a_purge_that_meets_version_conflicts_deletes_again_until_nothing_is_left(writer: IndexWriterV2) -> None:
    w, raced, org, ids = await _raced_writer(writer, races=1)
    removed = await w.purge(org, None)
    assert raced.answers[0]["version_conflicts"] > 0, "the race did not happen: the test proves nothing"
    assert removed == len(ids) and await writer.read(org, ids) == {}


async def test_a_purge_that_meets_conflicts_on_every_pass_raises_rather_than_report_a_partial_purge(
        writer: IndexWriterV2) -> None:
    w, raced, org, ids = await _raced_writer(writer, races=os_index.OS_PURGE_PASSES)
    with pytest.raises(os_index.PurgeNotFinished):
        await w.purge(org, None)
    assert all(a["version_conflicts"] > 0 for a in raced.answers)
    left = await writer.read(org, ids)
    assert left, "the raise reported documents left behind; there must be some"
    assert await writer.purge(org, None) == len(left) and await writer.read(org, ids) == {}
