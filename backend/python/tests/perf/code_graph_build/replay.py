"""A graph provider and facts source that serve one parsed repo (gen_corpus.py) from disk.

Nothing of the repo is held in memory here, so the resident set of a build run against it is the build's own.
Edges the build writes go to a counter, or to sqlite for the parity oracle.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from app.config.constants.arangodb import CollectionNames
from app.modules.code_graph.facts_source import RecordFacts
from app.services.graph_db.interface.graph_db_provider import CodeFileInfo

ORG, GROUP = "bench-org", "bench-repo"


class ReplayProvider:
    def __init__(self, db_path: str, files: int | None = None, keep_edges: str | None = None) -> None:
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        total = self.db.execute("SELECT count(*) FROM files").fetchone()[0]
        self.max_rowid = self.db.execute(
            "SELECT max(rowid) FROM (SELECT rowid FROM files ORDER BY rowid LIMIT ?)", (files or total,)).fetchone()[0]
        # The repo under test as its own table, keyed so a page is a seek: a subset is copied once, not filtered per page.
        if self.max_rowid < total:
            self.db.execute("CREATE TEMP TABLE sel(key TEXT PRIMARY KEY, record_id TEXT, doc TEXT) WITHOUT ROWID")
            self.db.execute("INSERT INTO sel SELECT key, record_id, doc FROM blocks WHERE record_id IN "
                            "(SELECT record_id FROM files WHERE rowid<=?)", (self.max_rowid,))
            self._blocks = "sel"
        else:
            self._blocks = "blocks"
        self.edges_written = 0
        self.edge_digest = 0
        self.refs_updated = 0
        self.write_calls = 0
        self.max_write_chunk = 0
        self.sink: sqlite3.Connection | None = None
        if keep_edges:
            self.sink = sqlite3.connect(keep_edges, check_same_thread=False)
            self.sink.execute("DROP TABLE IF EXISTS edges")
            self.sink.execute("CREATE TABLE edges(k TEXT PRIMARY KEY, v TEXT) WITHOUT ROWID")

    # -- reads the build makes
    async def count_nodes_by_filters(self, collection, filters=None, in_filters=None, transaction=None) -> int:
        return self.db.execute(f"SELECT count(*) FROM {self._blocks}").fetchone()[0]

    async def get_nodes_by_filters(self, collection, filters, return_fields=None, transaction=None, *, raise_on_error=False):  # noqa: ANN201
        assert collection == CollectionNames.RECORDS.value
        return [{"_key": r} for (r,) in self.db.execute("SELECT record_id FROM files WHERE rowid<=?", (self.max_rowid,))]

    async def get_file_paths_for_records(self, org_id, record_ids, transaction=None, raise_on_error=False) -> dict:
        out = {}
        ids = list(record_ids)
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            q = f"SELECT record_id, path, referenced FROM files WHERE record_id IN ({','.join('?' * len(part))})"
            for rid, path, ref in self.db.execute(q, part):
                out[rid] = CodeFileInfo(file_path=path, referenced_names=tuple(json.loads(ref)))
        return out

    async def get_documents_paginated(self, collection, skip=0, limit=50, filters=None, sort_field=None,  # noqa: ANN201
                                      transaction=None, raise_on_error=False, after_key=None, return_fields=None):
        rows = self.db.execute(
            f"SELECT doc FROM {self._blocks} WHERE key>? ORDER BY key LIMIT ?", (after_key or "", limit)).fetchall()
        docs = [json.loads(d) for (d,) in rows]
        if return_fields:
            docs = [{f: d.get(f) for f in return_fields} for d in docs]
        return docs

    async def get_edges_by_target_keys(self, **_kw) -> list:
        return []

    # -- writes
    async def batch_upsert_node_relations(self, edges, transaction=None, *, keep_newer=False) -> bool:
        self.write_calls += 1
        self.max_write_chunk = max(self.max_write_chunk, len(edges))
        for e in edges:
            self.edges_written += 1
            key = f"{e['_from']}|{e['_to']}|{e['relationshipType']}"
            val = json.dumps({k: e.get(k) for k in ("confidence", "resolution", "line", "context")}, sort_keys=True)
            self.edge_digest ^= int(hashlib.blake2b((key + val).encode(), digest_size=8).hexdigest(), 16)
            if self.sink is not None:
                self.sink.execute("INSERT OR REPLACE INTO edges VALUES(?,?)", (key, val))
        return True

    async def batch_update_nodes(self, nodes, collection, transaction=None) -> bool:
        self.refs_updated += len(nodes)
        return True

    async def update_nodes_if(self, collection, updates_by_key, conditions) -> list[str]:
        self.refs_updated += len(updates_by_key)
        return list(updates_by_key)

    async def delete_edges_by_source_keys(self, **_kw) -> int:
        return 0

    # -- the facts source
    async def load(self, org_id, record_ids) -> dict[str, RecordFacts]:
        out = {}
        ids = list(record_ids)
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            q = f"SELECT record_id, body FROM facts WHERE record_id IN ({','.join('?' * len(part))})"
            for rid, body in self.db.execute(q, part):
                f = json.loads(body)
                out[rid] = RecordFacts(pending_edges=f["pending"], type_table=f["types"], recognised=f["ok"])
        return out

    def close(self) -> None:
        if self.sink is not None:
            self.sink.commit()
        self.db.close()


def _unused() -> Any:  # noqa: ANN401
    return None
