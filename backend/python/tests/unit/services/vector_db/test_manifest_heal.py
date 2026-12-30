"""A collection whose manifest entry lost its model: the probe of its stored vectors, the start-up heal, the repair
command, and what a reader and a failed record are told until then."""

from __future__ import annotations

import hashlib
import io
import logging
import math
import random
from dataclasses import asdict
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.indexing_exceptions import IndexingError
from app.services.vector_db.collection_manifest import (
    MANIFEST_CONFIG_KEY,
    CollectionManifestStore,
    ManagedCollection,
)
from app.services.vector_db.collection_registry import CollectionRegistry
from app.services.vector_db.embed_probe import Verdict, probe_collection, verdict_of
from app.services.vector_db.embedder_fingerprint import (
    REPAIR_COMMAND,
    EmbedderLabelMissingError,
    EmbedderMismatchError,
)
from app.services.vector_db.errors import VectorsNotFetchable
from app.services.vector_db.manifest_repair import Configured, repair
from app.services.vector_db.models import CollectionConfig, ScrollResult, VectorPoint
from app.services.vector_db.strategies.single import SingleCollectionStrategy
from app.services.vector_db.strategy import QueryContext, RecordContext
from app.utils import user_errors
from app.utils.logger import log_record_fields
from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.log_capture import assert_not_logged, failure_line, logged_line
from tests.unit.services.vector_db.test_collection_registry import _make_config_service

ORG = "org-1"
_PAST_THE_END = "\uffff"  # a cursor past every point id
M3 = "BAAI/bge-m3"
LARGE = "BAAI/bge-large-en-v1.5"
DIM = 64
EPOCH_POINTER = "/services/vectordb/embedding_epoch/records/current"


def _unit(seed: str, dim: int = DIM) -> list[float]:
    rnd = random.Random(hashlib.sha256(seed.encode()).hexdigest())
    v = [rnd.gauss(0.0, 1.0) for _ in range(dim)]
    norm = math.sqrt(sum(x * x for x in v))
    return [x / norm for x in v]


class _Embedder:
    """Embeds a text as ``model`` would: the same text gives the same vector, another model an unrelated one."""

    def __init__(self, model: str, dim: int = DIM) -> None:
        self.model_name = model
        self.dim = dim
        self.calls: list[list[str]] = []

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        return [_unit(f"{self.model_name}|{t}", self.dim) for t in texts]


def _point(i: int, model: str, *, kind: str = "text", text: str | None = None) -> VectorPoint:
    text = f"chunk {i} of the handbook" if text is None else text
    vector = _unit(f"{model}|{text}") if kind != "image" else _unit(f"image-bytes-{i}")
    return VectorPoint(
        id=f"{i:08d}",
        dense_vector=vector,
        payload={
            "page_content": text,
            "metadata": {"orgId": ORG, "virtualRecordId": f"vr{i}", "blockId": f"b{i}", "blockType": kind},
        },
    )


async def _store(points: list[VectorPoint]) -> InMemoryVectorDBService:
    vdb = InMemoryVectorDBService()
    await vdb.create_collection("records", CollectionConfig(embedding_size=DIM))
    if points:
        await vdb.upsert_points("records", points)
    return vdb


async def _probe(vdb, model: str = M3, *, multimodal: bool = False):  # noqa: ANN202
    return await probe_collection(
        vdb, "records", _Embedder(model), org_ids=[ORG], multimodal=multimodal, rng=random.Random(7)
    )


# ---------------------------------------------------------------------------
# The probe
# ---------------------------------------------------------------------------


class TestProbe:
    async def test_the_building_model_passes(self) -> None:
        result = await _probe(await _store([_point(i, M3) for i in range(200)]))
        assert result.verdict is Verdict.PASS
        assert result.sampled == 128 and result.scanned == 200 and result.median >= 0.999 and result.minimum >= 0.999

    async def test_another_model_of_the_same_dimension_fails(self) -> None:
        result = await _probe(await _store([_point(i, M3) for i in range(200)]), LARGE)
        assert result.verdict is Verdict.FAIL and result.median < 0.5

    async def test_a_partly_rebuilt_collection_is_inconclusive_wherever_its_points_sit(self) -> None:
        # The oldest third (first in id and insertion order) is of the other model: a first page alone would say "fail".
        points = [_point(i, LARGE if i < 1000 else M3) for i in range(3000)]
        result = await _probe(await _store(points))
        assert result.verdict is Verdict.INCONCLUSIVE and result.median is not None

    async def test_a_few_points_of_another_model_keep_it_from_passing(self) -> None:
        assert verdict_of([1.0] * 28 + [0.0] * 4)[0] is Verdict.INCONCLUSIVE
        # One sampled point of another model is enough: the median and p5 alone would let it through.
        assert verdict_of([1.0] * 127 + [0.02])[0] is Verdict.INCONCLUSIVE

    def test_five_percent_of_another_models_points_almost_never_pass(self) -> None:
        # Draws of the probe's size from a collection of 20,000 points, 5 % of another model.
        rng = random.Random(11)
        population = [0.999] * 19_000 + [0.0] * 1_000
        passes = sum(verdict_of(rng.sample(population, 128))[0] is Verdict.PASS for _ in range(2_000))
        assert passes / 2_000 < 0.005

    async def test_five_percent_of_another_models_points_in_a_real_draw_do_not_pass(self) -> None:
        points = [_point(i, LARGE if i % 20 == 0 else M3) for i in range(2_000)]
        assert (await _probe(await _store(points))).verdict is Verdict.INCONCLUSIVE

    async def test_a_short_embedding_answer_is_inconclusive(self) -> None:
        vdb = await _store([_point(i, M3) for i in range(40)])
        embedder = _Embedder(M3)
        answer = embedder.aembed_documents

        async def two_of_them(texts):  # noqa: ANN202
            return (await answer(texts))[:2]

        embedder.aembed_documents = two_of_them
        result = await probe_collection(vdb, "records", embedder, org_ids=[ORG], multimodal=False)
        assert result.verdict is Verdict.INCONCLUSIVE and result.reason == "short_embedding_response"

    async def test_a_scan_still_reading_at_its_deadline_is_capped(self) -> None:
        import asyncio

        vdb = await _store([_point(i, M3) for i in range(40)])
        scroll = vdb.scroll

        async def slow(*args, **kwargs):  # noqa: ANN202
            await asyncio.sleep(1)
            return await scroll(*args, **kwargs)

        vdb.scroll = slow
        result = await probe_collection(
            vdb, "records", _Embedder(M3), org_ids=[ORG], multimodal=False, max_scan_seconds=0.05,
        )
        assert result.scan_capped

    async def test_every_chosen_point_of_a_block_with_many_points_is_found(self, monkeypatch) -> None:
        from app.services.vector_db import embed_probe

        monkeypatch.setattr(embed_probe, "_FETCH_PAGE", 3)  # fewer than one block's points: the fetch must page
        points = []
        for i in range(60):  # 20 blocks of three pieces each, as a long block's sentence points are
            point = _point(i, M3)
            point.payload["metadata"]["blockId"] = f"b{i // 3}"
            point.payload["metadata"]["virtualRecordId"] = f"vr{i // 3}"
            points.append(point)
        result = await _probe(await _store(points))
        assert result.verdict is Verdict.PASS and result.sampled == 60

    async def test_a_store_timeout_with_no_deadline_raises_instead_of_ending_the_scan(self) -> None:
        vdb = await _store([_point(i, M3) for i in range(2_500)])
        scroll, pages = vdb.scroll, []

        async def second_page_times_out(*args, **kwargs):  # noqa: ANN202
            pages.append(1)
            if len(pages) == 2:
                raise TimeoutError("the store timed out")
            return await scroll(*args, **kwargs)

        vdb.scroll = second_page_times_out
        with pytest.raises(TimeoutError):
            await _probe(vdb)

    async def test_a_capped_scan_fetches_and_embeds_nothing(self) -> None:
        vdb = await _store([_point(i, M3) for i in range(2_500)])
        vdb.scroll_with_vectors = AsyncMock(side_effect=AssertionError("nothing is fetched after a capped scan"))
        embedder = _Embedder(M3)
        result = await probe_collection(vdb, "records", embedder, org_ids=[ORG], multimodal=False, max_scan=1_000)
        assert result.verdict is Verdict.INCONCLUSIVE and result.reason == "scan_capped" and embedder.calls == []

    async def test_many_points_without_ids_make_it_inconclusive(self) -> None:
        points = [_point(i, M3) for i in range(100)]
        for point in points[:10]:  # 10 % cannot be found again, and could be another model's
            del point.payload["metadata"]["blockId"]
        result = await _probe(await _store(points))
        assert result.verdict is Verdict.INCONCLUSIVE and result.reason == "points_without_ids"

    @pytest.mark.parametrize("bad", [math.nan, math.inf], ids=["nan", "inf"])
    async def test_a_fresh_vector_that_is_not_finite_is_inconclusive(self, bad) -> None:
        # One such vector made its cosine NaN, which min() and the median then passed over.
        vdb = await _store([_point(i, M3) for i in range(40)])
        embedder = _Embedder(M3)
        answer = embedder.aembed_documents

        async def one_broken(texts):  # noqa: ANN202
            vectors = await answer(texts)
            vectors[0] = [bad, *vectors[0][1:]]
            return vectors

        embedder.aembed_documents = one_broken
        result = await probe_collection(vdb, "records", embedder, org_ids=[ORG], multimodal=False)
        assert result.verdict is Verdict.INCONCLUSIVE and result.reason == "embedding_not_finite"

    async def test_the_scan_reads_no_more_than_its_point_bound(self) -> None:
        vdb = await _store([_point(i, M3) for i in range(2_500)])
        result = await probe_collection(vdb, "records", _Embedder(M3), org_ids=[ORG], multimodal=False, max_scan=1_500)
        assert result.scan_capped and result.scanned == 1_500

    async def test_a_scan_that_ends_at_its_bound_has_seen_everything(self) -> None:
        # Not capped: every point was read, so the sample is of the whole collection.
        vdb = await _store([_point(i, M3) for i in range(1_000)])
        result = await probe_collection(vdb, "records", _Embedder(M3), org_ids=[ORG], multimodal=False, max_scan=1_000)
        assert not result.scan_capped and result.scanned == 1_000 and result.verdict is Verdict.PASS

    async def test_opposite_infinities_in_a_fresh_vector_are_inconclusive_not_an_error(self) -> None:
        # Several infinite components against stored components of both signs: their products are +inf and -inf.
        vdb = await _store([_point(i, M3) for i in range(40)])
        embedder = _Embedder(M3)
        answer = embedder.aembed_documents

        async def infinities(texts):  # noqa: ANN202
            vectors = await answer(texts)
            vectors[0] = [math.inf] * len(vectors[0])
            return vectors

        embedder.aembed_documents = infinities
        result = await probe_collection(vdb, "records", embedder, org_ids=[ORG], multimodal=False)
        assert result.verdict is Verdict.INCONCLUSIVE and result.reason == "embedding_not_finite"

    @pytest.mark.parametrize(("points", "capped"), [(1_000, False), (1_001, True)], ids=["exactly the bound", "one more"])
    async def test_a_cursor_after_a_full_last_page_is_not_taken_for_more_points(self, points, capped) -> None:
        # OpenSearch answers every full page with a cursor (opensearch.py, _scroll_page_with_vectors and scroll), the last
        # one included: a page that ends exactly at the bound does not say whether more points follow.
        vdb = await _store([_point(i, M3) for i in range(points)])
        scroll = vdb.scroll

        async def cursor_on_every_full_page(collection, scroll_filter, limit, offset=None, with_payload=None):  # noqa: ANN202
            if offset == _PAST_THE_END:
                return ScrollResult(points=[], next_offset=None)
            page = await scroll(collection, scroll_filter, limit, offset, with_payload=with_payload)
            if len(page.points) == limit and page.next_offset is None:
                page.next_offset = _PAST_THE_END
            return page

        vdb.scroll = cursor_on_every_full_page
        result = await probe_collection(vdb, "records", _Embedder(M3), org_ids=[ORG], multimodal=False, max_scan=1_000)
        assert result.scan_capped is capped and result.scanned == 1_000

    async def test_a_bounded_scan_says_so(self) -> None:
        vdb = await _store([_point(i, M3) for i in range(2_500)])
        result = await probe_collection(vdb, "records", _Embedder(M3), org_ids=[ORG], multimodal=False, max_scan=1_000)
        assert result.scan_capped and result.scanned == 1_000
        assert not (await _probe(vdb)).scan_capped

    @pytest.mark.parametrize("vector", [[1] + [0] * (DIM - 1), [2.0] + [0.0] * (DIM - 1)], ids=["ints", "not unit norm"])
    async def test_vectors_that_are_not_unit_floats_are_inconclusive(self, vector) -> None:
        points = [_point(i, M3) for i in range(20)]  # all of them are sampled
        points[3].dense_vector = vector
        result = await _probe(await _store(points))
        assert result.verdict is Verdict.INCONCLUSIVE and result.reason == "vectors_not_unit_floats"

    async def test_image_points_are_left_out_for_a_multimodal_embedder(self) -> None:
        # On a multimodal embedder an image's vector is of its bytes, not of its description.
        points = [_point(i, M3) for i in range(20)] + [_point(i, M3, kind="image") for i in range(20, 220)]
        vdb = await _store(points)
        assert (await _probe(vdb, multimodal=True)).verdict is Verdict.PASS
        assert (await _probe(vdb, multimodal=False)).verdict is not Verdict.PASS

    async def test_points_without_text_are_not_sampled(self) -> None:
        points = [_point(i, M3) for i in range(10)] + [_point(i, M3, text="") for i in range(10, 50)]
        result = await _probe(await _store(points))
        assert result.verdict is Verdict.INCONCLUSIVE and result.reason == "too_few_points" and result.sampled == 10

    async def test_an_empty_collection_has_nothing_to_judge(self) -> None:
        result = await _probe(await _store([]))
        assert result.sampled == 0 and result.verdict is Verdict.INCONCLUSIVE

    async def test_a_store_that_cannot_return_vectors_is_inconclusive(self) -> None:
        vdb = await _store([_point(i, M3) for i in range(40)])
        vdb.scroll_with_vectors = AsyncMock(side_effect=VectorsNotFetchable("redis: more matches than one query returns"))
        result = await _probe(vdb)
        assert result.verdict is Verdict.INCONCLUSIVE and result.reason == "vectors_not_fetchable"

    async def test_a_store_outage_raises_instead_of_deciding(self) -> None:
        vdb = await _store([_point(i, M3) for i in range(40)])
        vdb.scroll = AsyncMock(side_effect=ConnectionError("the vector store did not answer"))
        with pytest.raises(ConnectionError):
            await _probe(vdb)

    async def test_a_different_dimension_fails(self) -> None:
        vdb = await _store([_point(i, M3) for i in range(40)])
        result = await probe_collection(vdb, "records", _Embedder(M3, dim=32), org_ids=[ORG], multimodal=False)
        assert result.verdict is Verdict.FAIL and result.reason == "dimension_differs"


# ---------------------------------------------------------------------------
# The start-up heal
# ---------------------------------------------------------------------------


async def _registry(points: list[VectorPoint], *, model: str | None = None, config=None):  # noqa: ANN202
    config = config or _make_config_service()
    registry = CollectionRegistry(
        vector_db_service=await _store(points),
        strategy=SingleCollectionStrategy(),
        collection_config_factory=lambda size: CollectionConfig(embedding_size=size),
        manifest_store=CollectionManifestStore(config, MagicMock()),
        logger=logging.getLogger("tests.manifest_heal"),
    )
    await registry.manifest_store.record(ManagedCollection("records", "records", DIM, "single", model))
    return registry


async def _stored_model(registry) -> str | None:
    return (await registry.manifest_store.get("records", fresh=True, raise_if_unreadable=True)).embedding_model


async def _heal(registry, model: str = M3) -> list[str]:
    return (await registry.heal_unnamed_entries(_Embedder(model), model, org_ids=[ORG], multimodal=False)).healed


def _line(caplog, event: str, level: int = logging.WARNING) -> dict:
    """The fields of the one ``event`` line at ``level``."""
    return log_record_fields(logged_line(caplog.records, level, event))


class TestHeal:
    @pytest.fixture(autouse=True)
    def _private(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
        caplog.set_level(logging.DEBUG, logger="tests.manifest_heal")

    async def test_an_entry_whose_vectors_prove_the_model_is_named_and_searched(self, caplog) -> None:
        registry = await _registry([_point(i, M3) for i in range(100)])
        with pytest.raises(EmbedderLabelMissingError):
            await registry.resolve_for_query(QueryContext(org_id=ORG, embedding_model=M3))

        assert await _heal(registry) == ["records"]

        assert await _stored_model(registry) == M3
        assert _line(caplog, "vector.manifest_heal.healed", logging.INFO)["model"] == M3
        assert await registry.resolve_for_query(QueryContext(org_id=ORG, embedding_model=M3)) == ["records"]

    @pytest.mark.parametrize(
        ("points", "verdict"),
        [
            ([_point(i, LARGE) for i in range(100)], "fail"),
            ([_point(i, LARGE if i % 4 == 0 else M3) for i in range(100)], "inconclusive"),
        ],
        ids=["another model", "mixed"],
    )
    async def test_vectors_that_do_not_prove_the_model_leave_it_refused(self, caplog, points, verdict) -> None:
        registry = await _registry(points)
        assert await _heal(registry) == []
        assert await _stored_model(registry) is None
        line = _line(caplog, "vector.manifest_heal.refused")
        assert line["verdict"] == verdict and line["repair_command"] == REPAIR_COMMAND

    async def test_an_epoch_bound_to_another_model_leaves_it_refused(self, caplog) -> None:
        registry = await _registry([_point(i, M3) for i in range(100)])
        await registry.manifest_store.config_service.set_config(EPOCH_POINTER, {"token": "r1", "model": LARGE})
        assert await _heal(registry) == []
        assert await _stored_model(registry) is None
        line = _line(caplog, "vector.manifest_heal.refused")
        assert line["reason"] == "epoch_binds_another_model" and line["epoch_model"] == LARGE

    async def test_an_epoch_bound_to_the_same_model_heals(self) -> None:
        registry = await _registry([_point(i, M3) for i in range(100)])
        await registry.manifest_store.config_service.set_config(EPOCH_POINTER, {"token": "r1", "model": "bge-m3"})
        assert await _heal(registry) == ["records"]

    async def test_a_manifest_that_cannot_be_read_decides_nothing(self, caplog) -> None:
        registry = await _registry([_point(i, M3) for i in range(100)])
        registry.manifest_store.config_service.list_keys_in_directory.side_effect = ConnectionError("KV store down")
        assert await _heal(registry) == []
        failure_line(caplog.records, "vector.manifest_heal.skipped", "unavailable", logging.WARNING, "KV store down")

    async def test_a_model_recorded_while_the_heal_ran_is_never_replaced(self) -> None:
        registry = await _registry([_point(i, M3) for i in range(100)])
        store = registry.manifest_store
        read = store._read
        reads = []

        async def another_writer_lands_after_the_read(**kwargs):  # noqa: ANN202
            entries = await read(**kwargs)
            reads.append(kwargs)
            if len(reads) == 2:  # the write's own fresh read: the other writer lands between it and the write
                await store.config_service.set_config(
                    "/services/vectordb/collection_manifest/records",
                    asdict(ManagedCollection("records", "records", DIM, "single", LARGE)),
                )
            return entries

        store._read = another_writer_lands_after_the_read
        assert await _heal(registry) == []
        store._read = read
        assert await _stored_model(registry) == LARGE

    async def test_an_own_key_stored_without_the_model_field_is_healed(self) -> None:
        # An older shape or a hand edit: no embedding_model key at all, which parses as an entry that names no model.
        registry = await _registry([_point(i, M3) for i in range(100)])
        stored = asdict(ManagedCollection("records", "records", DIM, "single"))
        del stored["embedding_model"]
        await registry.manifest_store.config_service.set_config("/services/vectordb/collection_manifest/records", stored)
        assert await _heal(registry) == ["records"]
        assert await _stored_model(registry) == M3

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("acme", {"name": "globex"}),  # another collection's entry under this name
            ("memory", {"name": "memory"}),  # a records entry under the memory collection's own name
            ("memory", {"name": "memory", "collection_type": "a_later_type"}),
        ],
    )
    @pytest.mark.parametrize("model", [None, LARGE])
    async def test_an_entry_that_is_not_of_its_name_is_neither_healed_nor_dropped(self, key, value, model) -> None:
        registry = await _registry([_point(i, M3) for i in range(100)])
        config = registry.manifest_store.config_service
        stored = asdict(ManagedCollection("records", "records", DIM, "single", model)) | value
        path = f"/services/vectordb/collection_manifest/{key}"
        await config.set_config(path, stored)

        assert await _heal(registry) == ["records"]

        assert await config.get_config(path, use_cache=False) == stored

    async def test_a_label_another_replica_restored_first_counts_as_healed(self, caplog) -> None:
        registry = await _registry([_point(i, M3) for i in range(100)])
        store = registry.manifest_store
        read, reads = store._read, []

        async def the_other_replica_wins(**kwargs):  # noqa: ANN202
            entries = await read(**kwargs)
            reads.append(kwargs)
            if len(reads) == 2:  # between this write's read and its write, the same heal lands from another replica
                await store.config_service.set_config(
                    "/services/vectordb/collection_manifest/records",
                    asdict(ManagedCollection("records", "records", DIM, "single", M3)),
                )
            return entries

        store._read = the_other_replica_wins
        assert await _heal(registry) == ["records"]
        store._read = read
        assert_not_logged(caplog.records, "vector.manifest_heal.refused")

    async def test_an_epoch_bound_to_another_model_during_the_scan_is_seen(self, caplog) -> None:
        registry = await _registry([_point(i, M3) for i in range(100)])
        scroll = registry._vector_db_service.scroll
        config = registry.manifest_store.config_service

        async def relabelled_meanwhile(*args, **kwargs):  # noqa: ANN202
            await config.set_config(EPOCH_POINTER, {"token": "r2", "model": LARGE})
            return await scroll(*args, **kwargs)

        registry._vector_db_service.scroll = relabelled_meanwhile
        assert await _heal(registry) == []
        assert await _stored_model(registry) is None
        assert _line(caplog, "vector.manifest_heal.refused")["reason"] == "epoch_binds_another_model"

    async def test_vectors_the_store_cannot_return_are_a_refusal_not_an_empty_index(self, caplog) -> None:
        registry = await _registry([_point(i, M3) for i in range(100)])
        registry._vector_db_service.scroll_with_vectors = AsyncMock(side_effect=VectorsNotFetchable("too many matches"))
        assert await _heal(registry) == []
        assert _line(caplog, "vector.manifest_heal.refused")["reason"] == "vectors_not_fetchable"

    async def test_no_org_to_scan_is_a_refusal_not_an_empty_index(self, caplog) -> None:
        registry = await _registry([_point(i, M3) for i in range(100)])
        assert (await registry.heal_unnamed_entries(_Embedder(M3), M3, org_ids=[], multimodal=False)).healed == []
        assert _line(caplog, "vector.manifest_heal.refused")["reason"] == "no_orgs"

    async def test_a_collection_past_the_scan_bound_is_left_to_the_command(self, caplog, monkeypatch) -> None:
        from app.services.vector_db import collection_registry

        monkeypatch.setattr(collection_registry, "HEAL_SCAN_MAX_POINTS", 1_000)
        registry = await _registry([_point(i, M3) for i in range(2_500)])
        assert await _heal(registry) == []
        line = _line(caplog, "vector.manifest_heal.refused")
        assert line["reason"] == "scan_capped" and line["scanned_first"] == "lowest point ids"
        assert line["repair_command"] == REPAIR_COMMAND

    async def test_a_vector_store_outage_decides_nothing(self, caplog) -> None:
        registry = await _registry([_point(i, M3) for i in range(100)])
        registry._vector_db_service.scroll = AsyncMock(side_effect=ConnectionError("the vector store did not answer"))
        assert await _heal(registry) == []
        assert await _stored_model(registry) is None
        fields = failure_line(
            caplog.records, "vector.manifest_heal.skipped", "unavailable", logging.WARNING, "the vector store did not answer",
        )
        assert fields["collection"] == "records"

    async def test_an_entry_that_names_a_model_is_left_alone(self) -> None:
        registry = await _registry([_point(i, M3) for i in range(100)], model=LARGE)
        embedder = _Embedder(M3)
        assert (await registry.heal_unnamed_entries(embedder, M3, org_ids=[ORG], multimodal=False)).healed == []
        assert await _stored_model(registry) == LARGE and embedder.calls == []

    async def test_an_entry_without_points_waits_for_its_first_write(self, caplog) -> None:
        registry = await _registry([])
        assert await _heal(registry) == []
        assert await _stored_model(registry) is None
        assert _line(caplog, "vector.manifest_heal.empty", logging.DEBUG)["collection"] == "records"


async def _with_memory(registry):  # noqa: ANN202
    """A memory collection beside the records one, as a store with one space per org keeps it: its entry names no
    model on purpose (the model is each org's space's), and its points carry no record or block id."""
    vdb = registry._vector_db_service
    await vdb.create_collection("memory", CollectionConfig(embedding_size=DIM))
    await vdb.upsert_points("memory", [
        VectorPoint(id=f"m{i:07d}", dense_vector=_unit(f"memory {i}"),
                    payload={"page_content": f"memory {i}", "metadata": {"orgId": ORG, "partitionKey": "p", "ownerId": "u"}})
        for i in range(50)
    ])
    await registry.manifest_store.record(ManagedCollection("memory", "memory", DIM, "single"))
    scroll, scanned = vdb.scroll, []

    async def watched(collection, *args, **kwargs):  # noqa: ANN202
        scanned.append(collection)
        return await scroll(collection, *args, **kwargs)

    vdb.scroll = watched
    return scanned


class TestMemoryCollectionIsNotALostLabel:
    async def test_the_heal_leaves_it_alone(self, caplog) -> None:
        caplog.set_level(logging.DEBUG, logger="tests.manifest_heal")
        registry = await _registry([_point(i, M3) for i in range(100)])
        scanned = await _with_memory(registry)
        assert await _heal(registry) == ["records"]
        assert "memory" not in scanned
        assert_not_logged(caplog.records, "vector.manifest_heal.refused")

    async def test_the_command_does_not_list_it_or_write_it_even_forced(self) -> None:
        registry = await _registry([_point(i, M3) for i in range(100)], model=M3)
        scanned = await _with_memory(registry)
        code, shown = await _repair(registry)
        assert code == 0 and "memory" not in shown
        out = io.StringIO()
        code = await repair(
            registry, Configured(_Embedder(M3), "default", M3, False), [ORG], collection="memory", model=M3, force=True,
            sparse=False, logger=logging.getLogger("tests.manifest_heal"), out=out,
        )
        assert code == 1 and "memory" not in scanned
        assert (await registry.manifest_store.get("memory", fresh=True)).embedding_model is None


class TestHealAtStartup:
    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
        from app.services.vector_db import manifest_repair

        monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
        monkeypatch.setattr(manifest_repair, "HEAL_RETRY_WAITS", (0.0, 0.0))
        self.embedder = _Embedder(M3)
        monkeypatch.setattr(
            manifest_repair, "configured_embedder", AsyncMock(return_value=Configured(self.embedder, None, M3, False)),
        )
        caplog.set_level(logging.DEBUG, logger="tests.manifest_heal")

    @staticmethod
    def _graph():  # noqa: ANN205
        graph = MagicMock()
        graph.get_all_orgs = AsyncMock(return_value=[{"_key": ORG}])
        return graph

    async def test_a_heal_a_failed_read_skipped_is_tried_again(self) -> None:
        from app.services.vector_db.manifest_repair import heal_at_startup

        registry = await _registry([_point(i, M3) for i in range(100)])
        scroll, calls = registry._vector_db_service.scroll, []

        async def down_once(*args, **kwargs):  # noqa: ANN202
            calls.append(1)
            if len(calls) == 1:  # the store is still starting
                raise ConnectionError("the vector store did not answer")
            return await scroll(*args, **kwargs)

        registry._vector_db_service.scroll = down_once
        assert await heal_at_startup(registry, MagicMock(), self._graph(), logging.getLogger("tests.manifest_heal")) == ["records"]
        assert await _stored_model(registry) == M3

    async def test_a_refused_entry_is_not_probed_again_in_the_same_start(self) -> None:
        from app.services.vector_db.manifest_repair import heal_at_startup

        registry = await _registry([_point(i, LARGE) for i in range(100)])
        assert await heal_at_startup(registry, MagicMock(), self._graph(), logging.getLogger("tests.manifest_heal")) == []
        assert len(self.embedder.calls) == 1

    async def test_a_retry_probes_only_what_was_skipped(self) -> None:
        from app.services.vector_db.manifest_repair import heal_at_startup

        registry = await _registry([_point(i, M3) for i in range(100)])
        vdb = registry._vector_db_service
        await vdb.create_collection("records_b", CollectionConfig(embedding_size=DIM))
        await vdb.upsert_points("records_b", [_point(i, LARGE, text=f"other chunk {i}") for i in range(100)])
        await registry.manifest_store.record(ManagedCollection("records_b", "records", DIM, "single"))
        scroll, failed = vdb.scroll, []

        async def records_down_once(collection, *args, **kwargs):  # noqa: ANN202
            if collection == "records" and not failed:
                failed.append(1)
                raise ConnectionError("the vector store did not answer")
            return await scroll(collection, *args, **kwargs)

        vdb.scroll = records_down_once
        assert await heal_at_startup(registry, MagicMock(), self._graph(), logging.getLogger("tests.manifest_heal")) == ["records"]
        # records_b was refused (another model's vectors) on the first try: the retry does not embed its chunks again.
        assert sum(call[0].startswith("other chunk") for call in self.embedder.calls) == 1

    async def test_retries_are_bounded(self) -> None:
        from app.services.vector_db.manifest_repair import heal_at_startup

        registry = await _registry([_point(i, M3) for i in range(100)])
        registry._vector_db_service.scroll = AsyncMock(side_effect=ConnectionError("the vector store did not answer"))
        assert await heal_at_startup(registry, MagicMock(), self._graph(), logging.getLogger("tests.manifest_heal")) == []
        assert registry._vector_db_service.scroll.await_count == 3


# ---------------------------------------------------------------------------
# The refusal: a distinct error, sentence and record reason
# ---------------------------------------------------------------------------


class TestRefusal:
    @pytest.fixture(autouse=True)
    def _private(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")

    async def test_a_write_into_an_unnamed_entry_is_refused_as_label_missing(self) -> None:
        registry = await _registry([_point(i, M3) for i in range(10)])
        with pytest.raises(EmbedderLabelMissingError):
            await registry._record_in_manifest("records", RecordContext(org_id=ORG, embedding_model=M3), DIM)

    async def test_a_true_mismatch_keeps_its_own_error(self) -> None:
        registry = await _registry([_point(i, M3) for i in range(10)], model=LARGE)
        with pytest.raises(EmbedderMismatchError) as raised:
            await registry.resolve_for_query(QueryContext(org_id=ORG, embedding_model=M3))
        assert type(raised.value) is EmbedderMismatchError

    async def test_the_reader_is_told_the_label_is_missing_and_the_admin_log_names_the_command(self) -> None:
        from app.modules.retrieval.retrieval_service import (
            EMBEDDER_LABEL_MISSING_MESSAGE,
        )
        from tests.unit.modules.retrieval.test_evidence_permission_order import _points
        from tests.unit.modules.retrieval.test_narrow_access_fallback import (
            _Access,
            _FakeStore,
            _graph,
            _service,
        )

        readable = {f"r{i}" for i in range(5)}
        service = _service(_FakeStore(_points(5, 0)), _graph(_Access(readable, readable)))
        service.collection_registry.resolve_for_query = AsyncMock(side_effect=EmbedderLabelMissingError("records"))
        response = await service.search_with_filters(["q"], "alice", ORG, limit=5)
        assert response["status_code"] == 503 and response["message"] == EMBEDDER_LABEL_MISSING_MESSAGE
        assert "reindex" in response["message"] and "python" not in response["message"]
        assert "nothing needs to be reindexed" not in response["message"]  # an adopted index can be another model's
        (call,) = [c for c in service.logger.log.call_args_list if c.args[1] == "search.embedder_label_missing"]
        assert call.kwargs["extra"]["repair_command"] == REPAIR_COMMAND

    def test_the_gateway_repeats_the_sentence_word_for_word(self) -> None:
        from app.modules.retrieval.retrieval_service import (
            EMBEDDER_LABEL_MISSING_MESSAGE,
        )

        gateway = Path(__file__).resolve().parents[6] / "backend/nodejs/apps/src/libs/errors/reader-friendly.ts"
        if not gateway.exists():
            pytest.skip("the Node sources are not in this checkout")
        assert EMBEDDER_LABEL_MISSING_MESSAGE in gateway.read_text(encoding="utf-8")

    @pytest.mark.parametrize(
        ("refusal", "reason"),
        [
            (EmbedderLabelMissingError("records"), user_errors.INDEX_MODEL_LABEL_MISSING),
            (EmbedderMismatchError("records"), user_errors.INDEX_BUILT_WITH_ANOTHER_MODEL),
        ],
        ids=["label missing", "another model"],
    )
    def test_a_refused_write_gives_the_record_its_reason(self, refusal, reason) -> None:
        try:
            try:
                raise refusal
            except EmbedderMismatchError as e:
                raise IndexingError("Failed to get embedding model instance") from e
        except IndexingError as wrapped:
            assert user_errors.to_user_reason(wrapped) == reason


# ---------------------------------------------------------------------------
# The repair command
# ---------------------------------------------------------------------------


async def _repair(registry, *, model: str | None = None, force: bool = False, configured: str = M3, dim: int = DIM):  # noqa: ANN202
    out = io.StringIO()
    code = await repair(
        registry, Configured(_Embedder(configured, dim), "default", configured, False), [ORG],
        collection="records" if model else None, model=model, force=force, sparse=False,
        logger=logging.getLogger("tests.manifest_heal"), out=out,
    )
    return code, out.getvalue()


class TestRecordOnlyIfStill:
    """The conditional write never replaces what it did not read: a tombstone or another writer's fresh entry."""

    OWN = "/services/vectordb/collection_manifest/records"

    async def _tombstoned(self):  # noqa: ANN202
        config = _make_config_service()
        unnamed = ManagedCollection("records", "records", DIM, "single")
        await config.set_config(MANIFEST_CONFIG_KEY, {"records": asdict(unnamed)})  # the whole-map value names it
        await config.set_config(self.OWN, {"forgotten": True})  # and its own key forgets it
        return config, CollectionManifestStore(config, MagicMock()), unnamed

    async def test_a_tombstoned_own_key_is_not_written(self) -> None:
        config, store, unnamed = await self._tombstoned()
        assert await store.record(ManagedCollection("records", "records", DIM, "single", M3), only_if_still=unnamed) is False
        assert await config.get_config(self.OWN) == {"forgotten": True}

    async def test_a_writer_that_lands_after_a_tombstone_read_keeps_its_entry(self) -> None:
        config, store, unnamed = await self._tombstoned()
        read = store._read
        fresh = asdict(ManagedCollection("records", "records", DIM, "single", LARGE))

        async def writer_after_the_read(**kwargs):  # noqa: ANN202
            entries = await read(**kwargs)
            await config.set_config(self.OWN, fresh)
            return entries

        store._read = writer_after_the_read
        assert await store.record(ManagedCollection("records", "records", DIM, "single", M3), only_if_still=unnamed) is False
        assert await config.get_config(self.OWN) == fresh


class TestCommandEntry:
    @pytest.mark.parametrize(
        "argv", [["--apply"], ["--model", M3], ["--force"], ["--force", "--apply"], ["--force", "--model", M3]],
        ids=["apply without model", "model without apply", "force alone", "force without model", "force without apply"],
    )
    async def test_a_bad_combination_is_refused_before_any_store_is_opened(self, argv, monkeypatch) -> None:
        from app.containers.query import QueryAppContainer
        from app.services.vector_db.manifest_repair import _main

        monkeypatch.setattr(QueryAppContainer, "init", MagicMock(side_effect=AssertionError("no store is opened")))
        assert await _main(argv) == 2

    @pytest.mark.parametrize(
        ("attrs", "expected"),
        [
            ({"model_name": M3}, M3), ({"model": M3}, M3), ({"model_id": M3}, M3), ({}, "unknown"),
            ({"model_name": M3, "model": LARGE}, M3), ({"model": M3, "model_id": LARGE}, M3),
        ],
        ids=["model_name", "model", "model_id (Bedrock)", "names none", "model_name before model", "model before model_id"],
    )
    async def test_the_configured_model_is_named_as_the_index_write_path_names_it(self, attrs, expected, monkeypatch) -> None:
        # vectorstore.py (_build_embedding_model): model_name, else model, else model_id, else "unknown".
        from app.services.vector_db import manifest_repair

        client = type("Client", (), attrs)()
        entry = {"provider": "openAICompatible", "isDefault": True, "isMultimodal": True, "configuration": {"model": M3}}
        config = MagicMock()
        config.get_config = AsyncMock(return_value={"embedding": [{"provider": "other", "configuration": {}}, entry]})
        built = AsyncMock(return_value=client)
        monkeypatch.setattr("app.utils.llm.build_embeddings", built)
        configured = await manifest_repair.configured_embedder(config)
        assert (configured.model, configured.provider, configured.multimodal) == (expected, "openAICompatible", True)
        # The default entry, as indexing and search pick it; a build may add fields of its own to it.
        assert built.await_args.args[1]["configuration"] is entry["configuration"]

    async def test_with_no_saved_entry_it_is_the_built_in_model(self, monkeypatch) -> None:
        from app.services.vector_db import manifest_repair

        config = MagicMock()
        config.get_config = AsyncMock(return_value={})
        built = AsyncMock(return_value=type("Client", (), {"model_name": M3})())
        monkeypatch.setattr("app.utils.llm.build_embeddings", built)
        configured = await manifest_repair.configured_embedder(config)
        assert (configured.model, configured.provider, configured.multimodal) == (M3, None, False)
        assert built.await_args.args[1] is None

    async def test_the_embedder_is_the_one_start_up_reads_with_no_org_bound(self, monkeypatch) -> None:
        # A build may keep the AI models per org, and refuse to read them with none bound, as the heal and the command run.
        from app import edition_services
        from app.services.vector_db import manifest_repair

        entry = {"provider": "openAICompatible", "isDefault": True, "configuration": {"model": M3}}
        monkeypatch.setattr(edition_services, "startup_embedding_configs", AsyncMock(return_value=[entry]))
        built = AsyncMock(return_value=type("Client", (), {"model_name": M3})())
        monkeypatch.setattr("app.utils.llm.build_embeddings", built)
        config = MagicMock()
        config.get_config = AsyncMock(side_effect=AssertionError("the org's own document is not read"))
        assert (await manifest_repair.configured_embedder(config)).model == M3
        assert built.await_args.args[1] is entry

    async def test_settings_that_cannot_be_read_are_not_taken_for_none_saved(self, monkeypatch) -> None:
        from app.services.vector_db import manifest_repair

        monkeypatch.setattr("app.utils.llm.build_embeddings", AsyncMock(side_effect=AssertionError("nothing is built")))
        with pytest.raises(RuntimeError, match="KV store unreachable"):
            await manifest_repair.configured_embedder(_make_config_service(down=True))


class TestRepairCommand:
    @pytest.fixture(autouse=True)
    def _logs(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO, logger="tests.manifest_heal")

    async def test_it_shows_every_source_and_writes_nothing(self) -> None:
        config = _make_config_service()
        await config.set_config(MANIFEST_CONFIG_KEY, {"records": asdict(ManagedCollection("records", "records", DIM, "single", M3))})
        await config.set_config(EPOCH_POINTER, {"token": "t0"})
        registry = await _registry([_point(i, M3) for i in range(100)], config=config)

        code, shown = await _repair(registry)

        assert code == 0 and await _stored_model(registry) is None
        assert f"older whole-map:    {M3}" in shown and "epoch bound to:     no model" in shown
        assert "probe (configured): pass, 100 of 100 points" in shown and f"embedKey {M3}: 0 of 0" in shown

    async def test_apply_writes_on_a_pass(self, caplog) -> None:
        registry = await _registry([_point(i, M3) for i in range(100)])
        code, shown = await _repair(registry, model="bge-m3")
        assert code == 0 and await _stored_model(registry) == M3 and "written" in shown
        assert _line(caplog, "vector.manifest_repair.applied", logging.INFO)["forced"] is False

    @pytest.mark.parametrize("model", [LARGE, M3], ids=["another model than configured", "probe fails"])
    async def test_apply_refuses_without_a_pass_for_the_configured_model(self, caplog, model) -> None:
        registry = await _registry([_point(i, LARGE) for i in range(100)])
        code, _ = await _repair(registry, model=model)
        assert code == 1 and await _stored_model(registry) is None
        assert _line(caplog, "vector.manifest_repair.refused")["reason"] in {"model_not_configured", "probe_failed"}

    async def test_apply_refuses_when_the_epoch_binds_another_model(self, caplog) -> None:
        registry = await _registry([_point(i, M3) for i in range(100)])
        await registry.manifest_store.config_service.set_config(EPOCH_POINTER, {"token": "r1", "model": LARGE})
        code, _ = await _repair(registry, model=M3)
        assert code == 1 and await _stored_model(registry) is None
        assert _line(caplog, "vector.manifest_repair.refused")["reason"] == "epoch_binds_another_model"

    async def test_force_never_writes_over_a_probe_that_failed(self, caplog) -> None:
        registry = await _registry([_point(i, LARGE) for i in range(100)])
        code, shown = await _repair(registry, model=M3, force=True)
        assert code == 1 and await _stored_model(registry) is None and "  written:" not in shown
        assert _line(caplog, "vector.manifest_repair.refused")["reason"] == "probe_failed"

    async def test_force_writes_over_an_inconclusive_probe_and_says_so(self, caplog) -> None:
        registry = await _registry([_point(i, LARGE if i % 4 == 0 else M3) for i in range(100)])
        code, shown = await _repair(registry, model=M3, force=True)
        assert code == 0 and await _stored_model(registry) == M3 and "(forced)" in shown
        assert _line(caplog, "vector.manifest_repair.applied")["forced"] is True  # at WARNING

    async def test_a_failed_probe_says_what_to_do(self) -> None:
        registry = await _registry([_point(i, LARGE) for i in range(100)])
        _, shown = await _repair(registry)
        assert "configure the model that built them" in shown and "reindex" in shown

    async def test_a_store_timeout_mid_scan_writes_nothing(self) -> None:
        # The oldest 1,000 points are of the configured model, the rest of another; the second page times out.
        registry = await _registry([_point(i, M3 if i < 1_000 else LARGE) for i in range(10_000)])
        scroll, pages = registry._vector_db_service.scroll, []

        async def second_page_times_out(*args, **kwargs):  # noqa: ANN202
            pages.append(1)
            if len(pages) == 2:
                raise TimeoutError("the store timed out")
            return await scroll(*args, **kwargs)

        registry._vector_db_service.scroll = second_page_times_out
        with pytest.raises(TimeoutError):
            await _repair(registry, model=M3)
        assert await _stored_model(registry) is None

    async def test_a_capped_probe_is_refused_without_force_and_shown(self, caplog, monkeypatch) -> None:
        from app.services.vector_db import collection_registry

        probe = collection_registry.probe_collection

        async def capped(*args, **kwargs):  # noqa: ANN202
            return await probe(*args, **{**kwargs, "max_scan": 50})

        monkeypatch.setattr(collection_registry, "probe_collection", capped)
        registry = await _registry([_point(i, M3) for i in range(2_500)])
        code, shown = await _repair(registry, model=M3)
        assert code == 1 and await _stored_model(registry) is None and "scan capped" in shown
        assert _line(caplog, "vector.manifest_repair.refused")["reason"] == "scan_capped"

    async def test_force_still_refuses_another_dimension(self, caplog) -> None:
        registry = await _registry([_point(i, M3) for i in range(100)])
        code, _ = await _repair(registry, model=M3, force=True, dim=32)
        assert code == 1 and await _stored_model(registry) is None
        assert _line(caplog, "vector.manifest_repair.refused")["reason"] == "dimension_differs"
