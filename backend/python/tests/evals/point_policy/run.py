"""Can the default EMBED_POINT_POLICY move from A to C without hurting retrieval?

Indexes one sample of records under each policy, with the indexer's own document building
(``points.py``), into a scratch Qdrant collection per policy, then runs the production hybrid search
(dense + BM25 sparse, RRF fusion, ``QdrantService.query_nearest_points``) for queries built from the
sample (``queries.py``) and scores block-level hit@1/5/10 and MRR@10 per query kind (``metrics.py``).
It also reports points per record, total points, the Qdrant memory estimate per policy and every
provider call made. See README.md in this folder for the decision rule and a real run.

  cd backend/python
  # plan only: counts and estimates, no provider and no Qdrant
  python -m tests.evals.point_policy.run --blocks-dir /path/to/export --dry-run
  # offline harness check against a scratch Qdrant
  python -m tests.evals.point_policy.run --synthetic 12 --embedder hash --qdrant-host localhost
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import statistics
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

from app.modules.transformers import vectorstore as vs
from app.services.vector_db.const.const import PAYLOAD_KEYWORD_INDEXES
from app.services.vector_db.models import (
    CollectionConfig,
    FusionMethod,
    HybridSearchRequest,
)
from app.utils.query_instruction import instruct_query
from tests.evals.point_policy import metrics, sizing
from tests.evals.point_policy.points import (
    documents_for,
    embedding_batches,
    model_window,
    sparse_text,
    token_count,
)
from tests.evals.point_policy.points import vector_points as to_vector_points
from tests.evals.point_policy.providers import (
    Budget,
    BudgetExceeded,
    CountingEmbeddings,
    HashEmbeddings,
    real_embeddings,
    real_question_writer,
)
from tests.evals.point_policy.queries import (
    Query,
    QueryLimits,
    block_text,
    build_queries,
    question_candidates,
    question_is_held_out,
)
from tests.evals.point_policy.sample import (
    SampleRecord,
    load_records,
    synthetic_records,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from langchain_core.documents import Document
    from langchain_core.embeddings import Embeddings

    from app.services.vector_db.qdrant.qdrant import QdrantService

EVAL_ORG = "point-policy-eval"
COLLECTION_PREFIX = "point_policy_eval_"
# Container names of a live deployment; the eval refuses to write to them.
_LIVE_HOST_PREFIXES = ("pipeshub-ai", "pipeshub-")
_SEARCH_PAYLOAD = ["page_content", "metadata"]
_REQUESTS_PER_SEARCH = 16
_UPSERT_POINTS = 512
STAGING_RECORDS = 26_000


@dataclass
class Plan:
    records: int
    policies: dict[str, dict[str, Any]] = field(default_factory=dict)
    queries: dict[str, int] = field(default_factory=dict)
    unique_texts: int = 0
    unique_tokens: int = 0
    embed_calls_documents: int = 0
    embed_calls_queries: int = 0
    llm_calls: int = 0
    unreadable: list[str] = field(default_factory=list)

    @property
    def embed_calls(self) -> int:
        return self.embed_calls_documents + self.embed_calls_queries


def _args(argv: Sequence[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m tests.evals.point_policy.run", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--blocks-dir", type=Path, help="directory of exported record JSON (export_sample.py)")
    src.add_argument("--synthetic", type=int, metavar="N", help="N synthetic records instead of real ones")
    p.add_argument("--policies", default="A,C", help="policies to compare, baseline first (default A,C)")
    p.add_argument("--max-records", type=int, default=100)
    p.add_argument("--max-embed-calls", type=int, default=2000, help="hard cap on embedding requests")
    p.add_argument("--max-llm-calls", type=int, default=100, help="hard cap on question-writing calls")
    p.add_argument("--dry-run", action="store_true", help="print the plan and counts; call no provider or Qdrant")
    p.add_argument("--embedder", choices=("hash", "openai-compatible"), default="hash",
                   help="hash: offline, deterministic. openai-compatible: EVAL_EMBED_ENDPOINT/MODEL/API_KEY")
    p.add_argument("--dim", type=int, default=int(os.getenv("EVAL_EMBED_DIMENSIONS") or 1024),
                   help="vector size for the dry-run memory estimate (a real run reads it off the model)")
    p.add_argument("--generate-questions", action="store_true", help="also ask EVAL_LLM_* for one question a block")
    p.add_argument("--questions-per-record", type=int, default=1)
    p.add_argument("--sentence-long-per-record", type=int, default=3)
    p.add_argument("--sentence-short-per-record", type=int, default=1)
    p.add_argument("--rows-per-record", type=int, default=3)
    p.add_argument("--limit", type=int, default=20, help="points per search (search_with_filters default: 20)")
    p.add_argument("--margin", type=float, default=0.02, help="non-inferiority margin on hit@10")
    p.add_argument("--mrr-margin", type=float, default=0.03, help="non-inferiority margin on MRR@10")
    p.add_argument("--min-queries", type=int, default=30, help="fewest queries of a kind for it to be judged")
    p.add_argument("--extrapolate-records", type=int, default=STAGING_RECORDS)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--qdrant-host", default=os.getenv("QDRANT_HOST", "localhost"))
    p.add_argument("--qdrant-port", type=int, default=int(os.getenv("QDRANT_REST_PORT", "6333")))
    p.add_argument("--qdrant-grpc-port", type=int, default=int(os.getenv("QDRANT_PORT", "6334")))
    p.add_argument("--qdrant-api-key", default=os.getenv("QDRANT_API_KEY", ""))
    p.add_argument("--keep-collections", action="store_true")
    p.add_argument("--concurrency", type=int, default=4, help="embedding requests in flight")
    p.add_argument("--out", type=Path, help="write the JSON report here")
    p.add_argument("--embedding-cache", type=Path, help="a directory of document vectors to reuse across runs "
                   "(keyed by text hash; delete it with the sample)")
    return p.parse_args(argv)


def _limits(args: argparse.Namespace) -> QueryLimits:
    return QueryLimits(sentence_long=args.sentence_long_per_record, sentence_short=args.sentence_short_per_record,
                       row=args.rows_per_record)


async def build_documents(records: list[SampleRecord], policies: Sequence[str], window_for: dict[str, Any]
                          ) -> dict[str, dict[str, list[Document]]]:
    return {p: {r.virtual_record_id: await documents_for(r.blocks, r.virtual_record_id, EVAL_ORG, p, window_for.get(p))
                for r in records} for p in policies}


def _policy_counts(per_record: dict[str, list[Document]], dim: int) -> dict[str, Any]:
    ids = {vs.deterministic_point_id(d.metadata, d.page_content) for docs in per_record.values() for d in docs}
    per = [len({vs.deterministic_point_id(d.metadata, d.page_content) for d in docs}) for docs in per_record.values()]
    texts = [d.page_content for docs in per_record.values() for d in docs]
    calls = sum(len(embedding_batches(docs)) for docs in per_record.values())
    return {
        "points": len(ids),
        "points_per_record_mean": statistics.fmean(per) if per else 0.0,
        "points_per_record_median": statistics.median(per) if per else 0,
        "median_point_chars": statistics.median(len(t) for t in texts) if texts else 0,
        "tokens_embedded": sum(token_count(t) for t in texts),
        "production_embed_calls": calls,
        "memory_estimate": sizing.estimate(len(ids), dim),
    }


def make_plan(records: list[SampleRecord], docs: dict[str, dict[str, list[Document]]], queries: list[Query],
              args: argparse.Namespace, unreadable: list[str]) -> tuple[Plan, list[Document]]:
    plan = Plan(records=len(records), unreadable=unreadable)
    for policy, per_record in docs.items():
        plan.policies[policy] = _policy_counts(per_record, args.dim)
    unique: dict[str, Document] = {}
    for per_record in docs.values():
        for record_docs in per_record.values():
            for d in record_docs:
                unique.setdefault(d.page_content, d)
    unique_docs = list(unique.values())
    plan.unique_texts = len(unique_docs)
    plan.unique_tokens = sum(token_count(t) for t in unique)
    plan.embed_calls_documents = len(embedding_batches(unique_docs))
    for q in queries:
        plan.queries[q.kind] = plan.queries.get(q.kind, 0) + 1
    questions = 0
    if args.generate_questions:
        questions = min(len(question_candidates(records, args.questions_per_record, vs._min_words_for_sentence_embeddings(),
                                                args.seed)), args.max_llm_calls)
    plan.llm_calls = questions
    plan.embed_calls_queries = len(queries) + questions
    return plan, unique_docs


def _print_plan(plan: Plan, args: argparse.Namespace) -> None:
    print(json.dumps({"plan": asdict(plan) | {"embed_calls": plan.embed_calls},
                      "caps": {"max_records": args.max_records, "max_embed_calls": args.max_embed_calls,
                               "max_llm_calls": args.max_llm_calls if args.generate_questions else 0}},
                     indent=2, default=str))


def _text_key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _load_cache(path: Path | None) -> dict[str, np.ndarray]:
    """Vectors of an earlier run, memory-mapped: rows are read from disk when used, not held in RAM."""
    if path is None or not (path / "keys.npy").exists():
        return {}
    keys = np.load(path / "keys.npy")
    vectors = np.load(path / "vectors.npy", mmap_mode="r")
    return {k.decode(): vectors[i] for i, k in enumerate(keys)}


def _save_cache(path: Path | None, vectors: dict[str, np.ndarray]) -> None:
    if path is None or not vectors:
        return
    path.mkdir(parents=True, exist_ok=True)
    keys = list(vectors)
    first = vectors[keys[0]]
    # Written row by row into a file-backed array, so saving needs no second copy of every vector in RAM.
    tmp = path / "vectors.tmp.npy"
    out = np.lib.format.open_memmap(tmp, mode="w+", dtype=first.dtype, shape=(len(keys), first.shape[0]))
    for i, k in enumerate(keys):
        out[i] = vectors[k]
    out.flush()
    del out
    np.save(path / "keys.tmp.npy", np.array([k.encode() for k in keys], dtype="S64"))
    (path / "vectors.tmp.npy").replace(path / "vectors.npy")
    (path / "keys.tmp.npy").replace(path / "keys.npy")


def embedding_identity(embeddings: Embeddings | None) -> str:
    """What makes two embedders' vectors comparable: the client, its model, the dimensions it asks for and where it
    sends them. A cache is reused only under the same identity."""
    if embeddings is None:
        return ""
    parts = [f"{type(embeddings).__module__}.{type(embeddings).__qualname__}"]
    for attr in ("model", "model_name", "dimensions", "dim", "openai_api_base", "base_url"):
        value = getattr(embeddings, attr, None)
        if value is not None:
            parts.append(f"{attr}={value}")
    return "|".join(parts)


async def _embed_unique(unique_docs: list[Document], embeddings: Embeddings, concurrency: int,
                        cache_path: Path | None = None, identity: str = "") -> dict[str, np.ndarray]:
    """Each unique text's vector. With ``cache_path``, vectors of texts embedded by an earlier run (keyed by
    the text's hash, so the file holds no text) are reused, and the cache is written back. Each embedder
    ``identity`` has its own part of the cache: another model's vectors are never mixed with this one's queries."""
    gate = asyncio.Semaphore(concurrency)
    if cache_path is not None:
        cache_path = cache_path / f"embedder-{_text_key(identity)[:16]}"
    cache = _load_cache(cache_path)
    # float16 arrays, not lists of Python floats (20x the memory): A's points of a few hundred records run
    # past 100k, and must fit a 2 GB scratch container. The rounding moves a cosine by about 1e-6, far
    # below what the collection's int8 quantization does.
    vectors: dict[str, np.ndarray] = {}
    for d in unique_docs:
        hit = cache.get(_text_key(d.page_content))
        if hit is not None:
            vectors[d.page_content] = hit
    unique_docs = [d for d in unique_docs if d.page_content not in vectors]

    async def one(batch: list[Document]) -> None:
        async with gate:
            texts = [d.page_content for d in batch]
            out = await embeddings.aembed_documents(texts)
            vectors.update((t, np.asarray(v, dtype=np.float16)) for t, v in zip(texts, out, strict=True))

    await asyncio.gather(*(one(b) for b in embedding_batches(unique_docs)))
    if unique_docs:
        cache.update((_text_key(t), v) for t, v in vectors.items())
        _save_cache(cache_path, cache)
    return vectors


async def _qdrant(args: argparse.Namespace) -> QdrantService:
    from app.services.vector_db.qdrant.config import QdrantConfig
    from app.services.vector_db.qdrant.qdrant import QdrantService

    if args.qdrant_host.startswith(_LIVE_HOST_PREFIXES):
        raise SystemExit(f"refusing Qdrant host {args.qdrant_host!r}: that is a deployment's container, not a scratch one")
    return await QdrantService.create(QdrantConfig(
        host=args.qdrant_host, port=args.qdrant_port, grpc_port=args.qdrant_grpc_port, api_key=args.qdrant_api_key,
        prefer_grpc=True, timeout=120))


async def _wait_green(service: QdrantService, name: str, timeout_s: float = 300.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while True:
        info = await service._rest_get(f"/collections/{name}")
        if info.get("status") == "green" or time.monotonic() > deadline:
            return info
        await asyncio.sleep(1.0)


async def _index_policy(service: QdrantService, name: str, per_record: dict[str, list[Document]],
                        vectors: dict[str, np.ndarray], sparse_vectors: dict[str, Any], dim: int) -> dict[str, Any]:
    await service.create_collection(name, CollectionConfig(embedding_size=dim, enable_sparse=True))
    for field_name, schema in PAYLOAD_KEYWORD_INDEXES:
        await service.create_index(collection_name=name, field_name=field_name, field_schema=schema)
    for docs in per_record.values():
        for start in range(0, len(docs), _UPSERT_POINTS):
            part = docs[start:start + _UPSERT_POINTS]
            await service.upsert_points(name, to_vector_points(
                part, [vectors[d.page_content].astype(np.float32).tolist() for d in part], [sparse_vectors[sparse_text(d)] for d in part]))
    return await _wait_green(service, name)


async def _search(service: QdrantService, name: str, queries: list[Query], dense: list[list[float]],
                  sparse: list[Any], limit: int) -> list[list[dict[str, Any]]]:
    flt = await service.filter_collection(must={"orgId": EVAL_ORG})
    out: list[list[dict[str, Any]]] = []
    for start in range(0, len(queries), _REQUESTS_PER_SEARCH):
        requests = [
            HybridSearchRequest(dense_query=d, sparse_query=s, filter=flt, limit=limit,
                                fusion_method=FusionMethod.RRF, with_payload=_SEARCH_PAYLOAD)
            for d, s in zip(dense[start:start + _REQUESTS_PER_SEARCH], sparse[start:start + _REQUESTS_PER_SEARCH],
                            strict=True)
        ]
        out.extend([h.payload for h in hits] for hits in await service.query_nearest_points(name, requests))
    return out


async def _questions(records: list[SampleRecord], args: argparse.Namespace, budget: Budget) -> tuple[list[Query], dict]:
    writer = real_question_writer(budget)
    made: list[Query] = []
    dropped = 0
    for vrid, block_id, passage in question_candidates(records, args.questions_per_record,
                                                       vs._min_words_for_sentence_embeddings(), args.seed):
        if budget.llm_calls >= args.max_llm_calls:
            break
        q = await writer.question(passage)
        if q and question_is_held_out(q, passage):
            made.append(Query("question", q, vrid, block_id))
        else:
            dropped += 1
    return made, {"written": len(made), "dropped_copied_or_empty": dropped, "failures": writer.failures}


# The kinds where A has points C does not; without enough of them the run cannot answer the question.
REQUIRED_KINDS = ("sentence_long",)


def _verdict(deltas: dict[str, dict[str, Any]], min_n: int = 30) -> dict[str, Any]:
    """C may become the default when every judged kind is non-inferior and ``sentence_long`` was judged.
    ``sentence_short`` is reported, not judged: both policies store those blocks as one point."""
    decided = {k: d for k, d in deltas.items() if d.get("n", 0) >= min_n and k != "sentence_short"}
    failing = sorted(k for k, d in decided.items() if not d["non_inferior"])
    missing = [k for k in REQUIRED_KINDS if k not in decided]
    return {
        "kinds_judged": sorted(decided),
        "kinds_with_too_few_queries": sorted(k for k, d in deltas.items() if d.get("n", 0) < min_n),
        "required_kinds_missing": missing,
        "failing": failing,
        "switch_ok": bool(decided) and not failing and not missing,
    }


async def run(args: argparse.Namespace) -> dict[str, Any]:
    policies = [p.strip().upper() for p in args.policies.split(",") if p.strip()]
    if len(policies) < 2:
        raise SystemExit("--policies needs a baseline and at least one candidate")
    if args.blocks_dir:
        records, unreadable = load_records(args.blocks_dir, args.max_records, args.seed)
    else:
        records, unreadable = synthetic_records(min(args.synthetic, args.max_records), args.seed), []
    if not records:
        raise SystemExit("no records to evaluate")

    inner: Embeddings | None = None
    if not args.dry_run:
        inner = HashEmbeddings() if args.embedder == "hash" else real_embeddings()
    window_for = {p: await model_window(inner, p) for p in policies} if inner is not None else {}
    docs = await build_documents(records, policies, window_for)
    baseline = policies[0]
    stored = [d.page_content for per in docs.values() for ds in per.values() for d in ds]
    queries = build_queries(records, stored, _limits(args), vs._min_words_for_sentence_embeddings(), args.seed)
    plan, unique_docs = make_plan(records, docs, queries, args, unreadable)
    _print_plan(plan, args)
    over = plan.embed_calls > args.max_embed_calls or (args.generate_questions and plan.llm_calls > args.max_llm_calls)
    if args.dry_run:
        return {"plan": asdict(plan), "dry_run": True, "within_caps": not over}
    if over:
        raise SystemExit(f"plan needs {plan.embed_calls} embedding calls (cap {args.max_embed_calls}); "
                         "lower --max-records or raise the cap")

    budget = Budget(max_embed_calls=args.max_embed_calls, max_llm_calls=args.max_llm_calls)
    embeddings = CountingEmbeddings(inner, budget)
    question_report: dict[str, Any] = {}
    if args.generate_questions:
        generated, question_report = await _questions(records, args, budget)
        queries = queries + generated

    from app.services.vector_db.sparse_embeddings import SparseEmbedder

    sparse_embedder = SparseEmbedder()
    vectors = await _embed_unique(unique_docs, embeddings, args.concurrency, args.embedding_cache,
                                  embedding_identity(inner))
    dim = int(next(iter(vectors.values())).shape[0])
    sparse_texts = list(dict.fromkeys(sparse_text(d) for per in docs.values() for ds in per.values() for d in ds))
    sparse_vectors = dict(zip(sparse_texts, await sparse_embedder.embed_documents(sparse_texts), strict=True))
    query_dense = [await embeddings.aembed_query(instruct_query(inner, q.text)) for q in queries]
    query_sparse = [await sparse_embedder.embed_query(q.text) for q in queries]

    block_chars = {b.id: len(block_text(b)) for r in records for b in r.blocks.blocks}
    service = await _qdrant(args)
    run_id = uuid.uuid4().hex[:8]
    names = {p: f"{COLLECTION_PREFIX}{run_id}_{p.lower()}" for p in policies}
    report: dict[str, Any] = {"run_id": run_id, "records": len(records), "embedder": args.embedder,
                              "dim": dim, "limit": args.limit, "plan": asdict(plan), "policies": {},
                              "questions": question_report}
    outcomes: dict[str, list[metrics.Outcome]] = {}
    try:
        for policy in policies:
            info = await _index_policy(service, names[policy], docs[policy], vectors, sparse_vectors, dim)
            answers = await _search(service, names[policy], queries, query_dense, query_sparse, args.limit)
            units = [metrics.units_from_payloads(a) for a in answers]
            outcomes[policy] = [
                metrics.outcome(q.kind, u, q.target_block_id, q.virtual_record_id, block_chars)
                for q, u in zip(queries, units, strict=True)
            ]
            counts = plan.policies[policy]
            stored_points = int(info.get("points_count") or 0)
            report["policies"][policy] = {
                "collection": names[policy],
                "points_stored": stored_points,
                "points_per_record": stored_points / len(records),
                "points_per_record_median": counts["points_per_record_median"],
                "production_embed_calls": counts["production_embed_calls"],
                "tokens_embedded": counts["tokens_embedded"],
                "memory_sample": sizing.estimate(stored_points, dim, info),
                "memory_extrapolated": sizing.estimate(
                    round(stored_points / len(records) * args.extrapolate_records), dim, info),
                "extrapolated_records": args.extrapolate_records,
                "scores": {k: metrics.summarize(v) for k, v in metrics.by_kind(outcomes[policy]).items()},
                # Per query, in the order of report["queries"]: where the target ranked and what ranked first,
                # to tell which queries a policy loses.
                "ranks": [o.rank for o in outcomes[policy]],
                "top_blocks": [list(u[0].blocks) if u else [] for u in units],
            }
            if not args.keep_collections:
                # One policy's collection at a time: A's alone can fill a small scratch Qdrant.
                await service.delete_collection(names.pop(policy))
    finally:
        if not args.keep_collections:
            for name in names.values():
                try:
                    await service.delete_collection(name)
                except Exception as e:  # cleanup must not hide the run's own error
                    print(f"could not delete scratch collection {name}: {type(e).__name__}", file=sys.stderr)
        await service.disconnect()

    deltas: dict[str, dict[str, Any]] = {}
    for candidate in policies[1:]:
        base_groups, cand_groups = metrics.by_kind(outcomes[baseline]), metrics.by_kind(outcomes[candidate])
        deltas[candidate] = {k: metrics.paired_delta(base_groups[k], cand_groups[k], margin=args.margin,
                                                     mrr_margin=args.mrr_margin, seed=args.seed)
                             for k in base_groups}
    report["deltas_vs_" + baseline] = deltas
    report["verdict"] = {c: _verdict(d, args.min_queries) for c, d in deltas.items()}
    report["provider_calls"] = budget.to_dict()
    report["queries"] = [asdict(q) for q in queries]
    return report


def _summary(report: dict[str, Any]) -> str:
    lines = [f"records {report['records']}, embedder {report['embedder']}, dim {report['dim']}, "
             f"search limit {report['limit']} points"]
    for policy, p in report["policies"].items():
        mem = p["memory_extrapolated"]
        lines.append(f"\npolicy {policy}: {p['points_stored']} points, {p['points_per_record']:.1f} per record; "
                     f"at {p['extrapolated_records']} records ~{mem['points']} points, "
                     f"search working set {mem['indexBytes'] / 2**30:.2f} GiB, "
                     f"full vectors on disk {mem['fullVectorsDiskBytes'] / 2**30:.2f} GiB")
        lines.append(f"  {'kind':16} {'n':>5} {'hit@1':>6} {'hit@5':>6} {'hit@10':>6} {'mrr@10':>6} {'ctx_blocks':>10}")
        for kind, s in sorted(p["scores"].items()):
            if s.get("n"):
                lines.append(f"  {kind:16} {s['n']:>5} {s['hit@1']:>6.3f} {s['hit@5']:>6.3f} {s['hit@10']:>6.3f} "
                             f"{s['mrr@10']:>6.3f} {s['mean_context_blocks@10']:>10.1f}")
    for key, value in report.items():
        if key.startswith("deltas_vs_"):
            for cand, kinds in value.items():
                lines.append(f"\n{cand} - {key.removeprefix('deltas_vs_')} (95% CI):")
                for kind, d in sorted(kinds.items()):
                    if d.get("n"):
                        h, m, h1 = d["hit@10"], d["mrr@10"], d["hit@1"]
                        lines.append(f"  {kind:16} hit@1 {h1['delta']:+.3f} [{h1['ci_lo']:+.3f}, {h1['ci_hi']:+.3f}]  "
                                     f"hit@10 {h['delta']:+.3f} [{h['ci_lo']:+.3f}, {h['ci_hi']:+.3f}]  "
                                     f"mrr@10 {m['delta']:+.3f} [{m['ci_lo']:+.3f}, {m['ci_hi']:+.3f}]")
    lines.append(f"\nverdict: {json.dumps(report['verdict'])}")
    lines.append(f"provider calls: {json.dumps(report['provider_calls'])}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    args = _args(sys.argv[1:] if argv is None else argv)
    try:
        report = asyncio.run(run(args))
    except BudgetExceeded as e:
        print(f"stopped: {e}", file=sys.stderr)
        return 2
    if args.out:
        args.out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    if not report.get("dry_run"):
        print(_summary(report))
    elif not report["within_caps"]:
        print("the plan exceeds a cap: a real run would refuse to start", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
