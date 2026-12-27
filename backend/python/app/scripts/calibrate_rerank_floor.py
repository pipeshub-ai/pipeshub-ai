"""Calibrate the evidence cut's reranker score floor for one language.

Input: a labelled set as JSON (``docs``: id -> text, ``qs``: id -> query, ``qrels``: query id -> {doc id: grade}),
and the dense embeddings of its docs and queries (``.npy``, rows in the JSON's order) that pick each query's
first-stage candidates. The reranker the CPU tier ships scores each query's top ``--top-n`` candidates.

The floor is the highest score that still keeps, for at most ``--max-loss`` of the queries, every relevant passage
that reached the candidates, and the best passage of every answerable query. It also reports how many queries with
no relevant candidate (their relevant passages removed) would lose every passage to the floor: the share of
"nothing relevant" it can see.

Development tool only: it is not part of a deployment. ``--write`` rewrites ``evidence_floors.json`` in the source tree.

Run from backend/python (it reads the model from the Hugging Face cache):

    python -m app.scripts.calibrate_rerank_floor --data scifact.json --docs-npy D.npy --queries-npy Q.npy --language en
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

import numpy as np

from app.modules.reranker.local_model import CPU_RERANKER_MODEL, LocalReranker

FLOORS = Path(__file__).resolve().parents[1] / "modules/retrieval/context/evidence_floors.json"


def floor_for_loss(relevant_scores: list[list[float]], max_loss: float) -> float:
    """The highest floor under which at most ``max_loss`` of the queries lose a relevant candidate."""
    lowest = sorted(min(scores) for scores in relevant_scores if scores)
    if not lowest:
        raise ValueError("no query has a relevant candidate")
    allowed = int(max_loss * len(lowest))
    # Every query whose lowest relevant score is under the floor loses one; the floor sits at the allowed-th lowest.
    return float(np.nextafter(lowest[allowed], -np.inf)) if allowed < len(lowest) else float(lowest[-1])


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--docs-npy", type=Path, required=True)
    parser.add_argument("--queries-npy", type=Path, required=True)
    parser.add_argument("--language", required=True)
    parser.add_argument("--top-n", type=int, default=24)
    parser.add_argument("--max-loss", type=float, default=0.01)
    parser.add_argument("--write", action="store_true", help="store the floor in evidence_floors.json")
    args = parser.parse_args()

    data = json.loads(args.data.read_text())
    doc_ids, docs = list(data["docs"]), list(data["docs"].values())
    query_ids = list(data["qs"])
    dense_docs, dense_queries = np.load(args.docs_npy), np.load(args.queries_npy)
    reranker = LocalReranker(threads=2)

    relevant_scores: list[list[float]] = []
    for row, qid in enumerate(query_ids):
        relevant = {doc for doc, grade in data["qrels"].get(qid, {}).items() if grade > 0}
        order = np.argsort(-(dense_docs @ dense_queries[row]))
        candidates = [int(i) for i in order[: args.top_n]]
        scores = await reranker.scores(CPU_RERANKER_MODEL, data["qs"][qid], [docs[i] for i in candidates])
        kept = [s for i, s in zip(candidates, scores, strict=True) if doc_ids[i] in relevant]
        # The best passage must survive too.
        relevant_scores.append([*kept, max(scores)])
    floor = floor_for_loss(relevant_scores, args.max_loss)
    # The same queries with their relevant passages gone: the best of what is left.
    best_without_relevant = []
    for row, qid in enumerate(query_ids):
        relevant = {doc for doc, grade in data["qrels"].get(qid, {}).items() if grade > 0}
        order = np.argsort(-(dense_docs @ dense_queries[row]))
        candidates = [int(i) for i in order[: args.top_n] if doc_ids[int(i)] not in relevant]
        scores = await reranker.scores(CPU_RERANKER_MODEL, data["qs"][qid], [docs[i] for i in candidates])
        best_without_relevant.append(max(scores))
    seen_as_nothing = float(np.mean([best < floor for best in best_without_relevant]))
    print(json.dumps({  # noqa: T201 - the script's output
        "language": args.language, "queries": len(query_ids), "floor": round(floor, 4),
        "max_loss": args.max_loss, "unanswerable_flagged": round(seen_as_nothing, 3), "runtime": reranker.runtime,
    }))
    if args.write:
        stored = json.loads(FLOORS.read_text())
        stored["floors"][args.language] = round(floor, 4)
        FLOORS.write_text(json.dumps(stored, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
