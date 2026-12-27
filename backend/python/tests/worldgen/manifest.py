"""The manifest of a world: what was built, the measured shape, and oracle facts a test or a benchmark checks the stores against.

Every field is a function of the spec (no timings, no database answers), so one spec gives one ``sha256`` whether the world was only
planned or written to a database. The access facts come from the reference model of the read rule (``tests/permissions/oracle.py``,
written from the rule text, not the SQL), fed the same rows the loader writes.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from tests.permissions import oracle

from .world import FOLDER_MIME, Chunk, World, gen_chunk, h24, rnd, struct_rows

if TYPE_CHECKING:
    from pathlib import Path

FORMAT = 1
_KIND = {"organizations": "Organization", "apps": "App", "recordGroups": "RecordGroup", "records": "Record", "users": "User", "groups": "Group"}
_EDGE = {"belongsTo": "BELONGS_TO", "userAppRelation": "USER_APP_RELATION", "permission": "PERMISSION", "nodeRelations": "NODE_RELATION",
         "inheritPermissions": "INHERIT_PERMISSIONS"}


def rows_sha256(rows: object) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def chunk_facts(c: Chunk, g: dict, points: int) -> dict:
    """What the manifest keeps of one generated chunk: its counts, its shape and the digest of its rows."""
    return {"kind": c.kind, "records": g["info"]["records"], "indexed": g["info"]["indexed"], "points": points,
            "graph_rows": sum(map(len, g["nodes"].values())) + sum(map(len, g["edges"].values())) + len(g["links"]),
            "sha256": rows_sha256([g["nodes"], g["edges"], g["links"]]), "info": g["info"]}


@dataclass
class Manifest:
    spec: dict
    org_id: str
    counts: dict
    shape: dict
    viewers: list[dict]
    access: dict                     # {"records": [[id, kind, chunk, tags]], "admitted": {viewer key: [ids the oracle admits]}, "foreign_org": id}
    chunks: dict[str, dict] = field(repr=False)
    format: int = FORMAT

    @property
    def sha256(self) -> str:
        return rows_sha256(dataclasses.asdict(self))

    def write(self, path: Path) -> None:
        path.write_text(json.dumps({**dataclasses.asdict(self), "sha256": self.sha256}, sort_keys=True))

    @classmethod
    def read(cls, path: Path) -> Manifest:
        d = json.loads(path.read_text())
        want = d.pop("sha256")
        m = cls(**d)
        if m.sha256 != want:
            raise ValueError(f"manifest {path} does not match its own sha256: edited or truncated")
        return m


def assemble(w: World, chunks: dict[str, dict], *, sample_records: int = 600, sample_chunks: int = 12) -> Manifest:
    """The manifest of world ``w`` from the facts of every chunk (``chunk_facts``, in any order)."""
    missing = {c.name for c in w.chunks} - set(chunks)
    if missing:
        raise ValueError(f"no facts for {len(missing)} chunks, e.g. {sorted(missing)[:3]}")
    nodes, edges = struct_rows(w)
    facts = [chunks[c.name] for c in w.chunks]
    records = sum(f["records"] for f in facts)
    by_kind = Counter()
    for f in facts:
        by_kind[f["kind"]] += f["records"]
    info = Counter()
    depth: Counter = Counter()
    for f in facts:
        info.update({k: v for k, v in f["info"].items() if k in ("breaks", "restricted_pages", "deleted", "folders", "acl_records", "attachments")})
        depth.update({int(k): v for k, v in f["info"]["depth_hist"].items()})
    org_wide = sum(1 for c in w.chunks if c.kind != "kb" and w.rg_grants(c.j)[1])
    counts = {"records": records, "indexed": sum(f["indexed"] for f in facts), "points": sum(f["points"] for f in facts),
              "graph_rows": sum(f["graph_rows"] for f in facts) + sum(map(len, nodes.values())) + sum(map(len, edges.values())),
              "users": w.U, "groups": w.G, "apps": len(nodes["apps"]), "record_groups": len(nodes["recordGroups"]), "knowledge_bases": w.n_kb,
              **{k: info[k] for k in sorted(info)}}
    shape = {"kind_share": {k: round(v / records, 4) for k, v in sorted(by_kind.items())},
             "depth_hist": {str(k): depth[k] for k in sorted(depth)}, "max_depth": max(depth),
             "fanout_top": sorted((x for f in facts for x in f["info"].get("fanout_top", [])), reverse=True)[:5],
             "org_wide_record_groups": org_wide, "private_record_groups": len(nodes["recordGroups"]) - org_wide}
    viewers = [{"key": f"u{u}", "userId": f"uid-{w.tag}-{u}", "restricted": w.restricted(u), "readable_record_groups": w.readable_rgs(u)}
               for us in w.sample_viewers().values() for u in us]
    spec = dataclasses.asdict(w.spec)
    spec["org_id"] = w.oid
    return Manifest(spec, w.oid, counts, shape, viewers, access_sample(w, viewers, sample_records, sample_chunks), dict(sorted(chunks.items())))


# ---- oracle facts -----------------------------------------------------------------------------------------------------------

def _add_rows(g: dict, nodes: dict[str, list[dict]], edges: dict[str, list[dict]]) -> None:
    for coll, rows in nodes.items():
        if coll in _KIND:          # codeFiles and blocks carry no permission
            g["nodes"] += [{"kind": _KIND[coll], "id": d["id"], "props": d} for d in rows]
    for coll, rows in edges.items():
        for e in rows:
            g["edges"].append({"type": _EDGE[coll], "from": e["from_id"], "to": e["to_id"],
                               "props": {k: v for k, v in e.items() if k not in ("from_id", "from_collection", "to_id", "to_collection")}})


def _tags(c: Chunk, g: dict) -> dict[str, list[str]]:
    """The interesting shapes of each record: a sample takes them over plain records."""
    parent: dict[str, str] = {}
    for e in g["edges"]["nodeRelations"]:
        if e["relationshipType"] in ("PARENT_CHILD", "ATTACHMENT") and e["to_collection"] == "records":
            parent[e["to_id"]] = e["from_id"]
    inherits = {e["from_id"] for e in g["edges"]["inheritPermissions"]}
    acl = {e["to_id"] for e in g["edges"]["permission"]}

    def depth(r: str) -> int:
        d = 1
        while r in parent and d < 50:
            r, d = parent[r], d + 1
        return d
    out = {}
    for rec in g["nodes"]["records"]:
        rid, t = rec["id"], []
        if c.kind == "drive" and rid not in inherits and rid in parent:
            t.append("break")
        if rec.get("accessRule") == "RESTRICTED":
            t.append("restricted")
        if rid in acl:
            t.append("acl")
        if rec.get("isDeleted"):
            t.append("deleted")
        if rec.get("p_issueType") in ("Epic", "Subtask"):
            t.append(rec["p_issueType"].lower())
        if depth(rid) >= 6:
            t.append("deep")
        if rec.get("mimeType") == FOLDER_MIME:
            t.append("folder")
        out[rid] = t
    return out


def access_sample(w: World, viewers: list[dict], n_records: int, n_chunks: int) -> dict:
    """Viewer x record pairs and the oracle's verdict on each. The chunks: the first (very large) group of each kind and the first two
    knowledge bases, then random ones; about 40 % of each chunk's records are the interesting shapes (breaks, restricted, ACL, deep...)."""
    r = rnd("sample", w.seed, w.oid)
    first = [c for c in w.chunks if c.k == 0 or (c.kind == "kb" and c.k < 2)]
    rest = [c for c in w.chunks if c not in first]
    r.shuffle(rest)
    chunks = (first + rest)[:max(n_chunks, len(first))]
    g: dict = {"nodes": [], "edges": []}
    _add_rows(g, *struct_rows(w))
    picked: list[list] = []
    per_chunk = max(20, n_records // len(chunks))
    for c in chunks:
        gc = gen_chunk(w, c)
        _add_rows(g, gc["nodes"], gc["edges"])
        tags = _tags(c, gc)
        special = sorted(rid for rid, t in tags.items() if t)
        r.shuffle(special)
        chosen = special[:int(per_chunk * 0.4)]
        seen = set(chosen)
        plain = sorted(tags)
        r.shuffle(plain)
        for rid in plain:
            if len(chosen) >= per_chunk:
                break
            if rid not in seen:
                chosen.append(rid)
                seen.add(rid)
        picked += [[rid, c.kind, c.name, tags[rid]] for rid in chosen]
    store = oracle.Store(g)
    admitted = {}
    for v in viewers:
        ov = oracle.viewer(store, v["key"], w.oid)
        admitted[v["key"]] = [p[0] for p in picked if oracle.verdict(store, ov, p[0]).admitted]
    # an org id no world is built under: the refusal probe asks, bound to it, about this org's records
    return {"records": picked, "admitted": admitted, "foreign_org": h24("worldgen-foreign", w.oid)}
