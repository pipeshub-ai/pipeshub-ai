"""Parse a real source tree into the rows the code graph stores, for the build benchmark (G-43).

Runs the production path: CodeFileParser -> write_code_file_blocks_to_graph (against the in-memory fake
provider, one file at a time) -> the block documents, codeFiles row and blob facts that provider ended up
holding. The result is one sqlite file (``corpus.db``) the replay provider serves from disk, so the build
under test is the only thing that holds the repo in memory.

    python -m tests.perf.code_graph_build.gen_corpus --src <tree> --out <dir> --files 24000 [--workers 3]

Files are taken in sorted path order (whole directories, so includes resolve as in a real repo).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import multiprocessing as mp
import os
import sqlite3
import time
import uuid
from pathlib import Path

ORG, GROUP = "bench-org", "bench-repo"
EXTS = {".cc", ".cpp", ".h", ".hpp", ".c", ".hh", ".py", ".ts", ".js", ".java", ".go", ".rs"}


def _candidates(src: Path, limit: int, max_bytes: int) -> list[str]:
    out: list[str] = []
    for root, dirs, files in os.walk(src):
        dirs.sort()
        dirs[:] = [d for d in dirs if d not in {".git", "node_modules", "third_party"}]
        for name in sorted(files):
            p = Path(root, name)
            if p.suffix in EXTS and p.stat().st_size <= max_bytes:
                out.append(str(p.relative_to(src)))
                if len(out) >= limit:
                    return out
    return out


def _one(args: tuple[str, str, int]) -> tuple | None:
    src, rel, ordinal = args
    from app.config.constants.arangodb import CollectionNames
    from app.modules.code_graph.block_projection import (
        BlockProjectionContext,
        write_code_file_blocks_to_graph,
    )
    from app.modules.code_graph.facts_source import facts_from_blob_record
    from app.modules.parsers.code_parser import CodeFileParser
    from app.modules.parsers.code_parser.lang_config import detect_language
    from tests.unit.modules.code_graph.conftest import FakeGraphProvider

    global _PARSER  # noqa: PLW0603
    try:
        _PARSER  # noqa: B018
    except NameError:
        _PARSER = CodeFileParser()
    language = detect_language(rel.rsplit("/", 1)[-1])
    if not language:
        return None
    try:
        data = Path(src, rel).read_bytes()
        container = _PARSER.parse_to_blocks(data, rel.rsplit("/", 1)[-1], rel, language)
    except Exception:
        return None
    record_id = str(uuid.uuid5(uuid.NAMESPACE_URL, rel))
    graph = FakeGraphProvider()
    graph.code_files[record_id] = rel
    ctx = BlockProjectionContext(org_id=ORG, record_id=record_id, record_group_id=GROUP,
                                 connector_id="bench", language=language, file_path=rel)
    asyncio.run(write_code_file_blocks_to_graph(graph_provider=graph, context=ctx, block_containers=container))
    facts = facts_from_blob_record(record_id, {"block_containers": container.model_dump(mode="json", exclude_none=True)})
    docs = []
    for key, doc in graph.blocks.items():
        doc = dict(doc)  # noqa: PLW2901
        doc.update({"_key": key, "orgId": ORG, "recordGroupId": GROUP})
        docs.append(doc)
    _ = CollectionNames
    return (record_id, rel, language, docs, list(graph.referenced_names.get(record_id, ())),
            {"pending": facts.pending_edges, "types": facts.type_table, "ok": facts.recognised})


SCHEMA = """
CREATE TABLE IF NOT EXISTS blocks(key TEXT PRIMARY KEY, record_id TEXT, doc TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS files(record_id TEXT PRIMARY KEY, path TEXT, language TEXT, referenced TEXT, n_blocks INT);
CREATE TABLE IF NOT EXISTS facts(record_id TEXT PRIMARY KEY, body TEXT);
CREATE INDEX IF NOT EXISTS blocks_record ON blocks(record_id);
"""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--files", type=int, default=2000)
    ap.add_argument("--skip", type=int, default=0)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--max-blocks", type=int, default=0, help="stop once this many blocks are stored")
    ap.add_argument("--max-bytes", type=int, default=400_000)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    rels = _candidates(Path(a.src), a.files + a.skip, a.max_bytes)[a.skip:]
    db = sqlite3.connect(out / "corpus.db")
    db.executescript(SCHEMA)
    started = time.monotonic()
    done = blocks = 0
    with mp.get_context("spawn").Pool(a.workers) as pool:
        for res in pool.imap(_one, [(a.src, r, i) for i, r in enumerate(rels)], chunksize=16):
            done += 1
            if res is None:
                continue
            rid, rel, lang, docs, referenced, facts = res
            db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?)", (rid, rel, lang, json.dumps(referenced), len(docs)))
            db.executemany("INSERT OR REPLACE INTO blocks VALUES(?,?,?)", [(d["_key"], rid, json.dumps(d)) for d in docs])
            db.execute("INSERT OR REPLACE INTO facts VALUES(?,?)", (rid, json.dumps(facts)))
            blocks += len(docs)
            if a.max_blocks and blocks >= a.max_blocks:
                break
            if done % 500 == 0:
                db.commit()
                print(f"{done}/{len(rels)} files {blocks} blocks {time.monotonic() - started:.0f}s", flush=True)
    db.commit()
    print(f"DONE files={done} blocks={blocks} secs={time.monotonic() - started:.0f}")


if __name__ == "__main__":
    main()
