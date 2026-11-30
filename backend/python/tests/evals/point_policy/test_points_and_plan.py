"""The eval's points come from the indexer itself, and a dry run calls nothing and respects its caps."""
import asyncio
import json
import os

import pytest

from app.modules.transformers import vectorstore as vs
from tests.evals.point_policy import run as eval_run
from tests.evals.point_policy.points import documents_for, point_policy, vector_points
from tests.evals.point_policy.providers import (
    Budget,
    BudgetExceeded,
    CountingEmbeddings,
    HashEmbeddings,
)
from tests.evals.point_policy.sample import SampleRecord, load_record, synthetic_records
from tests.evals.point_policy.sizing import estimate


@pytest.fixture
def record() -> SampleRecord:
    return synthetic_records(1, seed=11)[0]


async def test_policy_a_writes_sentence_and_row_points_and_c_groups_rows(record) -> None:
    a = await documents_for(record.blocks, record.virtual_record_id, "o", "A")
    c = await documents_for(record.blocks, record.virtual_record_id, "o", "C")
    long_blocks = [b for b in record.blocks.blocks if b.type.value == "text" and len(b.data.split()) > 100]
    assert long_blocks
    for b in long_blocks:
        assert sum(d.metadata["blockId"] == b.id for d in a) > 1
        assert sum(d.metadata["blockId"] == b.id for d in c) == 1
    a_rows = [d for d in a if d.metadata.get("blockType") == "table_row"]
    c_rows = [d for d in c if d.metadata.get("blockType") == "table_row"]
    assert len(a_rows) == 12
    assert [len(d.metadata["rowBlockIds"]) for d in c_rows] == [5, 5, 2]
    assert len(c) < len(a)


async def test_the_policy_is_restored_after_building(record, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBED_POINT_POLICY", "B")
    await documents_for(record.blocks, record.virtual_record_id, "o", "C")
    assert os.environ["EMBED_POINT_POLICY"] == "B"
    monkeypatch.delenv("EMBED_POINT_POLICY")
    with point_policy("C"):
        assert vs._point_policy() == "C"
    assert "EMBED_POINT_POLICY" not in os.environ
    with pytest.raises(ValueError):
        with point_policy("Z"):
            pass


async def test_points_carry_the_production_id_and_payload(record) -> None:
    docs = await documents_for(record.blocks, record.virtual_record_id, "o", "C")
    points = vector_points(docs, [[0.0]] * len(docs), [None] * len(docs))
    assert points[0].id == vs.deterministic_point_id(docs[0].metadata, docs[0].page_content)
    assert points[0].payload["page_content"] == docs[0].page_content
    assert points[0].payload["metadata"]["orgId"] == "o"
    assert points[0].payload["connectorIds"] == ["point-policy-eval"]


def test_a_stored_record_document_and_a_bare_container_both_load(tmp_path, record) -> None:
    blocks = record.blocks.model_dump(mode="json")
    (tmp_path / "x.json").write_text(json.dumps({"virtual_record_id": "vr-1", "block_containers": blocks}))
    (tmp_path / "vr-2.json").write_text(json.dumps(blocks))
    assert load_record(tmp_path / "x.json").virtual_record_id == "vr-1"
    loaded = load_record(tmp_path / "vr-2.json")
    assert loaded.virtual_record_id == "vr-2" and len(loaded.blocks.blocks) == len(record.blocks.blocks)


def test_the_budget_refuses_the_call_that_would_cross_the_cap() -> None:
    budget = Budget(max_embed_calls=1)
    emb = CountingEmbeddings(HashEmbeddings(dim=8), budget)
    asyncio.run(emb.aembed_documents(["a", "b"]))
    with pytest.raises(BudgetExceeded):
        asyncio.run(emb.aembed_query("c"))
    assert budget.embed_calls == 1 and budget.embed_texts == 2


def test_hash_embeddings_are_deterministic_unit_vectors() -> None:
    e = HashEmbeddings(dim=32)
    v = e.embed_query("billing review in Oslo")
    assert v == e.embed_query("billing review in Oslo")
    assert abs(sum(x * x for x in v) - 1) < 1e-9


def test_memory_scales_with_points() -> None:
    small, big = estimate(1000, 1024), estimate(5000, 1024)
    assert big["indexBytes"] == pytest.approx(5 * small["indexBytes"], rel=0.01)
    assert small["quantization"] == "scalar"
    info = {"points_count": 10, "config": {"params": {"vectors": {"dense": {"size": 8}}}},
            "payload_schema": {"f": {"points": 30}}}
    scaled = estimate(100, 8, info)
    assert scaled["payloadIndexBytes"] == 300 * 65 and scaled["source"] == "scratch collection"


def test_a_dry_run_builds_no_provider_and_reports_the_plan(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    def refuse(*a: object, **k: object) -> None:
        raise AssertionError("a dry run must not build a provider")

    monkeypatch.setattr(eval_run, "real_embeddings", refuse)
    monkeypatch.setattr(eval_run, "HashEmbeddings", refuse)
    monkeypatch.setattr(eval_run, "real_question_writer", refuse)
    monkeypatch.setattr(eval_run, "_qdrant", refuse)
    args = eval_run._args(["--synthetic", "4", "--dry-run", "--embedder", "openai-compatible",
                           "--generate-questions", "--max-embed-calls", "10"])
    report = asyncio.run(eval_run.run(args))
    plan = report["plan"]
    assert report["dry_run"] and report["within_caps"] is False  # 4 records need more than 10 calls
    assert plan["records"] == 4 and plan["llm_calls"] == 4
    assert plan["policies"]["A"]["points"] > plan["policies"]["C"]["points"]
    assert plan["embed_calls_queries"] == sum(plan["queries"].values()) + plan["llm_calls"]
    assert '"plan"' in capsys.readouterr().out


def test_max_records_caps_a_directory_sample(tmp_path) -> None:
    for r in synthetic_records(5, seed=1):
        (tmp_path / f"{r.virtual_record_id}.json").write_text(json.dumps(r.blocks.model_dump(mode="json")))
    (tmp_path / "broken.json").write_text("{")
    records, unreadable = eval_run.load_records(tmp_path, max_records=6, seed=0)
    assert len(records) == 5 and unreadable == ["broken.json: JSONDecodeError"]
    assert len(eval_run.load_records(tmp_path, max_records=2, seed=0)[0]) == 2


def test_a_live_deployment_host_is_refused() -> None:
    args = eval_run._args(["--synthetic", "1", "--qdrant-host", "pipeshub-ai-qdrant-1"])
    with pytest.raises(SystemExit, match="refusing"):
        asyncio.run(eval_run._qdrant(args))


def test_the_verdict_needs_long_block_sentences_judged() -> None:
    ok = {"n": 40, "non_inferior": True}
    assert eval_run._verdict({"all": ok, "row_cell": ok})["switch_ok"] is False
    assert eval_run._verdict({"all": ok, "sentence_long": ok})["switch_ok"] is True
    assert eval_run._verdict({"all": ok, "sentence_long": {"n": 40, "non_inferior": False}})["failing"] == ["sentence_long"]


async def test_policy_w_keeps_rows_and_block_points_and_caps_sentence_points_a_block(record, monkeypatch) -> None:
    monkeypatch.setenv("EMBED_SENTENCE_POINTS_PER_BLOCK", "3")
    a = await documents_for(record.blocks, record.virtual_record_id, "o", "A")
    w = await documents_for(record.blocks, record.virtual_record_id, "o", "W")

    def kinds(docs: list) -> tuple[list, list, list]:
        return ([d for d in docs if d.metadata.get("blockType") == "table_row"],
                [d for d in docs if d.metadata.get("isBlock") is True and d.metadata.get("blockType") == "text"],
                [d for d in docs if d.metadata.get("isBlock") is False and d.metadata.get("blockType") == "text"])

    (a_rows, a_blocks, a_subs), (w_rows, w_blocks, w_subs) = kinds(a), kinds(w)
    assert [d.page_content for d in w_rows] == [d.page_content for d in a_rows]
    assert [d.page_content for d in w_blocks] == [d.page_content for d in a_blocks]
    assert 0 < len(w_subs) < len(a_subs)
    assert all(sum(d.metadata["blockId"] == b for d in w_subs) <= 3 for b in {d.metadata["blockId"] for d in w_subs})


async def test_the_embedding_cache_skips_texts_an_earlier_run_embedded(tmp_path) -> None:
    from langchain_core.documents import Document

    cache = tmp_path / "vectors"
    first = [Document(page_content=t) for t in ("alpha one", "beta two")]
    budget = Budget(max_embed_calls=10)
    before = await eval_run._embed_unique(first, CountingEmbeddings(HashEmbeddings(), budget), 1, cache)
    calls = budget.embed_calls
    again = await eval_run._embed_unique([*first, Document(page_content="gamma three")],
                                         CountingEmbeddings(HashEmbeddings(), budget), 1, cache)
    assert budget.embed_calls == calls + 1
    assert all((again[t] == v).all() for t, v in before.items())
    assert set(again) == {"alpha one", "beta two", "gamma three"}
    assert all(b"alpha" not in f.read_bytes() for f in cache.rglob("*") if f.is_file())


async def test_the_embedding_cache_is_not_shared_across_embedders(tmp_path) -> None:
    """Another model's document vectors would be scored against this model's query vectors."""
    from langchain_core.documents import Document

    cache = tmp_path / "vectors"
    docs = [Document(page_content=t) for t in ("alpha one", "beta two")]
    budget = Budget(max_embed_calls=10)
    small, large = HashEmbeddings(dim=8), HashEmbeddings(dim=16)
    await eval_run._embed_unique(docs, CountingEmbeddings(small, budget), 1, cache, eval_run.embedding_identity(small))
    calls = budget.embed_calls
    other = await eval_run._embed_unique(docs, CountingEmbeddings(large, budget), 1, cache,
                                         eval_run.embedding_identity(large))
    assert budget.embed_calls > calls and all(v.shape == (16,) for v in other.values())
    calls = budget.embed_calls
    again = await eval_run._embed_unique(docs, CountingEmbeddings(HashEmbeddings(dim=8), budget), 1, cache,
                                         eval_run.embedding_identity(HashEmbeddings(dim=8)))
    assert budget.embed_calls == calls and all(v.shape == (8,) for v in again.values())
