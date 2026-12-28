"""The world of one organisation, as pure data: no database, no product import.

Everything is a function of the ``WorldSpec`` (seed, org id, size, shape), so two runs of one spec yield byte-identical rows and ids,
and a resumed load rewrites exactly the rows it lost. ``load.py`` writes the rows; ``manifest.py`` turns them into oracle facts.

A world is a set of chunks, one per record group (a drive, a space, a project, a repository) or knowledge base, plus the org's shared
structure (``struct_rows``: the org, its connectors, users, nested groups, record groups and their grants). Record ids are unique
within the org; the organisation is the only scope.
"""
from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from collections.abc import Iterator

FOLDER_MIME = "application/vnd.google-apps.folder"
APP_META = {"drive": ("DRIVE", "Drive", "DRIVE"), "wiki": ("CONFLUENCE", "Confluence", "CONFLUENCE_SPACES"),
            "ticket": ("JIRA", "Jira", "PROJECT"), "code": ("GITHUB", "GitHub", "REPOSITORY"), "kb": ("KB", "KB", None)}
REC_TYPE = {"drive": "FILE", "wiki": "WEBPAGE", "ticket": "TICKET", "code": "CODE_FILE", "kb": "FILE"}
BLOCKS_PER_FILE = 8
CROSS_EDGES_PER_FILE = 42      # CALLS 32 + IMPORTS_FROM 8 + INHERITS 2; with 8 structural edges about 50 edges per code file
VOCAB = 100_000
T0 = 1_700_000_000_000
WORDS = ["handle", "build", "parse", "render", "load", "save", "fetch", "update", "create", "delete", "merge", "split", "route", "auth",
         "cache", "queue", "index", "query", "token", "session", "config", "client", "server", "worker", "event", "stream", "batch", "retry"]


@dataclass(frozen=True)
class Shape:
    """The declared distributions. The generator draws from them and the shape tests hold the generated world to them."""

    # (kind, share of the org's records, records per record group); knowledge bases take kb_share on top
    mix: tuple[tuple[str, float, int], ...] = (("drive", 0.35, 4000), ("wiki", 0.25, 1500), ("ticket", 0.25, 3000), ("code", 0.10, 500))
    kb_share: float = 0.05
    big_group_weight: int = 25            # group 0 of each kind is one very large drive / space / project, as a real org has
    records_per_user: int = 500           # users = records / this, clamped to [min_users, max_users]; groups = users / 10
    min_users: int = 100
    max_users: int = 3000
    restricted_user_every: int = 10       # every 10th user is in one leaf group only (a narrow viewer)
    folder_share: tuple[tuple[str, float], ...] = (("drive", 0.15), ("kb", 0.06))
    max_depth: tuple[tuple[str, int], ...] = (("drive", 8), ("wiki", 8), ("kb", 4), ("ticket", 3), ("code", 3))
    trash_every: int = 50                 # every 50th connector record is deleted (2 %), in delete batches of 500
    item_acl: float = 0.075               # records with 1-3 direct grants of their own, besides breaks and restricted pages
    break_folder: float = 0.04            # drive folders / files with an inheritance break (own ACL, no inherit edge)
    break_file: float = 0.01
    restricted_page: float = 0.03         # wiki pages with accessRule RESTRICTED (own ACL and inherit)
    org_wide_every: int = 50              # every 50th record group is shared with the whole org; the rest are private to 1-3 groups
    attachment: float = 0.2               # wiki pages with an attachment

    def folder(self, kind: str) -> float:
        return dict(self.folder_share).get(kind, 0.0)

    def depth(self, kind: str) -> int:
        return dict(self.max_depth)[kind]


@dataclass(frozen=True)
class WorldSpec:
    """What to build. ``records`` is the size knob: from a few hundred (CI) to 10M; users, groups and record groups scale with it."""

    records: int = 10_000
    seed: int = 1
    org_id: str = ""                      # blank: derived from the seed
    vectors: bool = True
    points_per_record: float = 11.6       # mean vector points per indexed record (today's chunking); 3 keeps a 10M world's points near 30M
    dim: int = 1024
    terms: int = 20                       # sparse terms per point (real 400-token chunks carry 60-150: postings here are a lower bound)
    shape: Shape = field(default_factory=Shape)

    @property
    def org(self) -> str:
        return self.org_id or h24("worldgen", self.seed)


def h24(*parts: object) -> str:
    return hashlib.md5("/".join(map(str, parts)).encode()).hexdigest()[:24]


def rnd(*parts: object) -> random.Random:
    return random.Random("/".join(map(str, parts)))   # a str seed is hashed with SHA-512: stable across processes and PYTHONHASHSEED


@dataclass(frozen=True)
class Chunk:
    name: str          # unique within the world, also the progress key
    kind: str          # drive | wiki | ticket | code | kb
    k: int             # index within the kind
    n: int             # records (before attachments)
    rg: str            # record group id (for kb: its app id)
    app: str
    j: int             # record group index (grants are a function of it); -1 for a knowledge base
    prefix: str        # record id prefix


class World:
    """The deterministic description of one org: its principals, its grants and its chunks."""

    def __init__(self, spec: WorldSpec) -> None:
        self.spec, self.s, self.seed, self.oid = spec, spec.shape, spec.seed, spec.org
        self.tag = self.oid[:8]
        n = spec.records
        self.U = max(self.s.min_users, min(self.s.max_users, n // self.s.records_per_user))
        self.G = max(24, self.U // 10)
        self.R = max(2, self.G // 10)          # tier 0: [0,R) roots; tier 1: [R,4R) children of tier 0; tier 2: [4R,G) children of tier 1
        self.chunks: list[Chunk] = []
        j = 0
        for kind, share, per in self.s.mix:
            total = int(n * share)
            groups = max(4, total // per)
            w = [self.s.big_group_weight if k == 0 else 1 for k in range(groups)]
            sizes = [total * x // sum(w) for x in w]
            sizes[0] += total - sum(sizes)
            for k in range(groups):
                self.chunks.append(Chunk(f"{kind}-{k}", kind, k, sizes[k], f"{kind[0]}g{k}", self.app(kind), j, f"{kind[0]}{k}_"))
                j += 1
        nkb = max(50, int(n * self.s.kb_share))
        small = min(10, nkb // 3000)                      # a few small KBs beside the big one (a KB is an app of its own)
        big = nkb if not small else int(nkb * 0.6)
        self.chunks.append(Chunk("kb-0", "kb", 0, big, self.app("kb"), self.app("kb"), -1, "k0_"))
        for k in range(1, small + 1):
            m = (nkb - big) // small + (1 if k <= (nkb - big) % small else 0)
            self.chunks.append(Chunk(f"kb-{k}", "kb", k, m, self.kb_app(k), self.kb_app(k), -1, f"k{k}_"))
        self.n_kb = small + 1

    def chunk(self, name: str) -> Chunk:
        return next(c for c in self.chunks if c.name == name)

    def app(self, kind: str) -> str:
        return f"app-{kind}"

    def kb_app(self, k: int) -> str:
        return self.app("kb") if k == 0 else f"app-kb{k}"

    # ---- principals ------------------------------------------------------------------------------------------------------------
    def restricted(self, u: int) -> bool:
        return u % self.s.restricted_user_every == 0

    def parent_group(self, g: int) -> int | None:
        if g < self.R:
            return None
        if g < 4 * self.R:
            return (g - self.R) % self.R
        return self.R + (g - 4 * self.R) % (3 * self.R)

    def ancestors(self, g: int) -> list[int]:
        out = []
        p = self.parent_group(g)
        while p is not None:
            out.append(p)
            p = self.parent_group(p)
        return out

    def user_groups(self, u: int) -> list[int]:
        """Groups a user is in, every ancestor included (a connector writes the flattened closure; the provider does not walk group-in-group edges)."""
        r = rnd("ug", self.seed, self.oid, u)
        leaves = range(self.R, self.G)
        out: set[int] = set()
        for g in r.sample(leaves, 1 if self.restricted(u) else min(8, len(leaves))):
            out.add(g)
            out.update(self.ancestors(g))
        return sorted(out)

    def kb_member(self, u: int, k: int = 0) -> bool:
        return u % 10 < 3 if k == 0 else (u + k) % 10 < 2

    def rg_grants(self, j: int) -> tuple[list[int], bool]:
        """Groups that may read record group j, and whether the whole org may."""
        r = rnd("rgg", self.seed, self.oid, j)
        return r.sample(range(self.G), r.choice((1, 2, 2, 3))), j % self.s.org_wide_every == 7 % self.s.org_wide_every

    def readable_rgs(self, u: int) -> list[str]:
        """Names of the record groups user u reads through its groups or the org (knowledge bases aside)."""
        mine = set(self.user_groups(u))
        out = []
        for c in self.chunks:
            if c.kind == "kb":
                continue
            gs, org_wide = self.rg_grants(c.j)
            if org_wide or mine.intersection(gs):
                out.append(c.name)
        return out

    def sample_viewers(self, n_each: int = 12) -> dict[str, list[int]]:
        r = rnd("viewers", self.seed, self.oid)
        restricted = [u for u in range(self.U) if self.restricted(u)]
        normal = [u for u in range(self.U) if not self.restricted(u)]
        return {"restricted": sorted(r.sample(restricted, min(n_each, len(restricted)))), "normal": sorted(r.sample(normal, min(n_each, len(normal))))}


# ---- one chunk -----------------------------------------------------------------------------------------------------------------

def url_fields(c: Chunk, rid: str, i: int) -> dict:
    """webUrl (and the external id / issue key the lookups resolve) per connector kind."""
    if c.kind == "ticket":
        return {"webUrl": f"https://wg.atlassian.example/browse/ZT{c.k}-{i}"}
    if c.kind == "wiki":
        return {"webUrl": f"https://wg.atlassian.example/wiki/spaces/S{c.k}/pages/{i}"}
    if c.kind == "drive":
        return {"webUrl": f"https://drive.example/file/d/{rid}/view", "externalRecordId": rid}
    if c.kind == "code":
        return {"webUrl": f"https://git.example/wg/r{c.k}/blob/main/f{i}.py"}
    return {}


def _rec(w: World, c: Chunk, rid: str, name: str, i: int, r: random.Random, **kw: object) -> dict:
    d = {"id": rid, "orgId": w.oid, "recordName": name, "recordType": REC_TYPE[c.kind], "origin": "UPLOAD" if c.kind == "kb" else "CONNECTOR",
         "connectorId": c.app, "connectorName": APP_META[c.kind][0], "virtualRecordId": "v" + rid, "indexingStatus": "COMPLETED", "externalRecordId": "x" + rid,
         "createdAtTimestamp": T0 + i * 1000, "updatedAtTimestamp": T0 + i * 1000 + r.randrange(10**6),
         "sizeInBytes": r.randrange(1_000, 5_000_000), "mimeType": "text/html" if c.kind == "wiki" else "application/octet-stream", "recordGroupId": c.rg, "version": 1}
    d.update(url_fields(c, rid, i))
    d.update(kw)
    return d


def _perm(frm: str, fcoll: str, to: str, tcoll: str, typ: str = "USER") -> dict:
    return {"from_id": frm, "from_collection": fcoll, "to_id": to, "to_collection": tcoll, "type": typ, "role": "READER"}


def _rel(frm: str, fcoll: str, to: str, tcoll: str, rel: str) -> dict:
    return {"from_id": frm, "from_collection": fcoll, "to_id": to, "to_collection": tcoll, "relationshipType": rel}


def gen_chunk(w: World, c: Chunk) -> dict:
    """Rows of one chunk: {'nodes': {coll: [doc]}, 'edges': {coll: [edge]}, 'links': [code edges], 'indexed': [record id], 'info': {...}}."""
    s = w.s
    r = rnd("chunk", w.seed, w.oid, c.name)
    nodes: dict[str, list[dict]] = {"records": []}
    E: dict[str, list[dict]] = {"belongsTo": [], "nodeRelations": [], "inheritPermissions": [], "permission": []}
    indexed: list[str] = []
    depth: dict[str, int] = {}
    folders: list[str] = []
    kids: dict[str, int] = {}
    ids: list[str] = []
    kb_hot: list[str] = []
    epics: list[str] = []
    stories: list[str] = []
    rg = c.rg
    maxd = s.depth(c.kind)
    info = {"breaks": 0, "restricted_pages": 0, "deleted": 0, "folders": 0, "acl_records": 0, "attachments": 0}
    for i in range(c.n):
        rid = f"{c.prefix}{i}"
        is_folder = c.kind in ("drive", "kb") and (i == 0 or r.random() < s.folder(c.kind))
        extra: dict = {}
        # parent: heavy-tailed fan-out (a few huge folders), deep chains (recent folders) and top-level items
        parent = None
        if c.kind == "ticket":      # epic -> story -> subtask (depth <= 3), most stories under a recent epic
            role = "Epic" if (i == 0 or r.random() < 0.03) else ("Subtask" if stories and r.random() < 0.25 else "Story")
            if role == "Story" and epics and r.random() < 0.7:
                parent = epics[-1 - int(r.random() ** 2 * min(50, len(epics)))]
            elif role == "Subtask":
                parent = stories[-1 - int(r.random() ** 2 * min(200, len(stories)))]
            (epics if role == "Epic" else stories if role == "Story" else []).append(rid)
            extra["p_issueType"] = role      # records refuse unknown properties; p_* is the schema's open namespace
        elif c.kind == "kb":
            if i and kb_hot and r.random() < 0.25:
                parent = kb_hot[0]
            elif folders and r.random() < 0.5:
                parent = folders[int(len(folders) * r.random() ** 2)]
        else:
            pool = folders if c.kind == "drive" else (ids[-400:] if c.kind == "wiki" else [])
            if pool:
                x = r.random()
                if x < 0.55:
                    parent = pool[-1 - int(r.random() ** 2 * min(8, len(pool)))]
                elif x < 0.85:
                    parent = pool[int(len(pool) * r.random() ** 3)]
        if parent is not None and depth[parent] >= maxd:
            parent = None
        d = depth[parent] + 1 if parent else 1
        depth[rid] = d
        if is_folder:
            extra |= {"mimeType": FOLDER_MIME, "recordType": "FILE"}     # FOLDER is not a recordType: the folder mime marks it
            info["folders"] += 1
        elif c.kind != "kb" and i % s.trash_every == 0:
            # one time per delete batch of 500, as the product's one statement writes it
            extra |= {"isDeleted": True, "deleteBatchId": f"{c.name}-{i // 500}", "deletedByUserId": "u1",
                      "deletedAtTimestamp": 1_750_000_000_000 + min(i // 500 * 500 + 450, (c.n - 1) // s.trash_every * s.trash_every)}
            info["deleted"] += 1
        if c.kind == "code":
            extra |= {"filePath": f"pkg{i % 23}/mod{i % 7}/f{i}.py", "language": "python", "extension": "py"}
        is_break = c.kind == "drive" and parent is not None and r.random() < (s.break_folder if is_folder else s.break_file)
        is_restricted = c.kind == "wiki" and parent is not None and r.random() < s.restricted_page
        if is_restricted:
            extra["accessRule"] = "RESTRICTED"
            info["restricted_pages"] += 1
        info["breaks"] += is_break
        nodes["records"].append(_rec(w, c, rid, f"{'dir' if is_folder else 'item'} {i} {WORDS[i % len(WORDS)]}", i, r, **extra))
        ids.append(rid)
        if is_folder:
            folders.append(rid)
            if c.kind == "kb" and not kb_hot:
                kb_hot.append(rid)
        if c.kind == "kb":
            E["belongsTo"].append({"from_id": rid, "from_collection": "records", "to_id": c.app, "to_collection": "apps"})
            if parent:
                kids[parent] = kids.get(parent, 0) + 1
                E["nodeRelations"].append(_rel(parent, "records", rid, "records", "PARENT_CHILD"))
                E["inheritPermissions"].append({"from_id": rid, "from_collection": "records", "to_id": parent, "to_collection": "records"})
            else:                # a root upload hangs off its KB app (the App is its hierarchy parent)
                E["nodeRelations"].append(_rel(c.app, "apps", rid, "records", "PARENT_CHILD"))
        else:
            pid, pcoll = (parent, "records") if parent else (rg, "recordGroups")
            kids[pid] = kids.get(pid, 0) + 1
            E["nodeRelations"].append(_rel(pid, pcoll, rid, "records", "PARENT_CHILD"))
            if not is_break:
                E["inheritPermissions"].append({"from_id": rid, "from_collection": "records", "to_id": pid, "to_collection": pcoll})
            E["belongsTo"].append({"from_id": rid, "from_collection": "records", "to_id": rg, "to_collection": "recordGroups"})
            if is_break or is_restricted or r.random() < s.item_acl:          # 1-3 direct grants to users or groups
                info["acl_records"] += 1
                for _ in range(r.choice((1, 2, 3))):
                    if r.random() < 0.7:
                        E["permission"].append(_perm(f"u{r.randrange(w.U)}", "users", rid, "records"))
                    else:
                        E["permission"].append(_perm(f"g{r.randrange(w.G)}", "groups", rid, "records", "GROUP"))
        if c.kind == "ticket" and i > 5:                        # a link to an earlier issue
            E["nodeRelations"].append(_rel(rid, "records", ids[r.randrange(i)], "records", "LINKED_TO"))
        if not is_folder:
            indexed.append(rid)
        if c.kind == "wiki" and r.random() < s.attachment:
            aid = f"{rid}a"
            nodes["records"].append(_rec(w, c, aid, f"attachment {i}", i, r, recordType="FILE", mimeType="application/pdf"))
            E["nodeRelations"].append(_rel(rid, "records", aid, "records", "ATTACHMENT"))
            E["inheritPermissions"].append({"from_id": aid, "from_collection": "records", "to_id": rid, "to_collection": "records"})
            E["belongsTo"].append({"from_id": aid, "from_collection": "records", "to_id": rg, "to_collection": "recordGroups"})
            depth[aid] = d + 1
            indexed.append(aid)
            info["attachments"] += 1
    info |= {"records": len(nodes["records"]), "indexed": len(indexed), "max_depth": max(depth.values(), default=0), "depth_hist": {}}
    for v in depth.values():
        info["depth_hist"][v] = info["depth_hist"].get(v, 0) + 1
    if kids:
        hot = max(kids, key=kids.get)
        info["hot"] = [hot, kids[hot], "records" if hot != rg else "recordGroups"]
        info["fanout_top"] = sorted(kids.values(), reverse=True)[:5]
    links: list[dict] = []
    if c.kind == "code":
        links = _gen_code(w, c, nodes, ids, r, info)
        for doc in nodes["records"]:      # the record schema has no filePath/language/extension: they live on codeFiles
            for k in ("filePath", "language", "extension"):
                doc.pop(k, None)
    return {"nodes": nodes, "edges": E, "links": links, "indexed": indexed, "info": info}


def block_key(record_id: str, qualified_name: str) -> str:
    """== app.modules.code_graph.block_projection.block_key_for (kept here so the world needs no product import)."""
    return hashlib.sha256(f"{record_id}:{qualified_name}".encode()).hexdigest()[:32]


def _gen_code(w: World, c: Chunk, nodes: dict, ids: list[str], r: random.Random, info: dict) -> list[dict]:
    """codeFiles + blocks (symbols) + structural and cross-file edges of one repository."""
    nodes["codeFiles"], nodes["blocks"] = [], []
    links: list[dict] = []
    syms: list[list[str]] = []
    for fi, rid in enumerate(ids):
        rec = nodes["records"][fi]
        nodes["codeFiles"].append({"id": rid, "orgId": w.oid, "filePath": rec["filePath"], "language": "python", "connectorId": c.app, "recordGroupId": c.rg})
        bl = []
        for b in range(BLOCKS_PER_FILE):
            qn = "file_summary:1" if b == 0 else (f"class:C{fi}" if b == 1 else f"function:{WORDS[(fi + b) % len(WORDS)]}{b}")
            bid = block_key(rid, qn)
            nodes["blocks"].append({"id": bid, "orgId": w.oid, "recordId": rid, "recordGroupId": c.rg, "connectorId": c.app, "name": qn.split(":")[1],
                                    "nameFolded": qn.split(":")[1].lower(), "index": b, "isBlockGroup": b == 1, "isExternal": False, "parentBlockId": None,
                                    "kind": "file_summary" if b == 0 else ("class" if b == 1 else "function"), "qualifiedName": qn, "startLine": b * 20,
                                    "endLine": b * 20 + 19, "language": "python", "parserVersion": "1"})
            bl.append(bid)
            links.append(_code_edge(w, c, "records/" + rid, "blocks/" + bid, "CONTAINS", None, None))
        syms.append(bl)
    n = len(ids)
    seen: set[tuple[str, str, str]] = set()
    for fi in range(n):
        for _ in range(CROSS_EDGES_PER_FILE):
            x = r.random()
            # callee file: a neighbour in the same package (60 %), a hub (30 %, power law), anywhere (10 %)
            tf = (fi - fi % 23 + r.randrange(23)) % n if x < 0.6 else (int(n * r.random() ** 3) if x < 0.9 else r.randrange(n))
            if tf == fi:
                continue
            roll = r.random()
            rel, tb = ("CALLS", 2 + r.randrange(BLOCKS_PER_FILE - 2)) if roll < 0.76 else (("IMPORTS_FROM", 0) if roll < 0.95 else ("INHERITS", 1))
            fb = 2 + r.randrange(BLOCKS_PER_FILE - 2) if rel == "CALLS" else (0 if rel == "IMPORTS_FROM" else 1)
            key = (syms[fi][fb], syms[tf][tb], rel)
            if key in seen:
                continue
            seen.add(key)
            links.append(_code_edge(w, c, "blocks/" + key[0], "blocks/" + key[1], rel, "EXTRACTED", r.randrange(1, 400)))
    info["code_files"] = n
    info["code_edges"] = len(links)
    return links


def _code_edge(w: World, c: Chunk, frm: str, to: str, rel: str, conf: str | None, line: int | None) -> dict:
    d = {"_from": frm, "_to": to, "relationshipType": rel, "constraintName": f"code_graph:{rel.lower()}:{frm}:{to}", "orgId": w.oid, "recordGroupId": c.rg,
         "source": "code_graph", "createdAtTimestamp": T0, "updatedAtTimestamp": T0, "buildId": "worldgen"}
    if conf:
        d["confidence"], d["line"] = conf, line
    return d


# ---- vectors ------------------------------------------------------------------------------------------------------------------

def point_plan(w: World, c: Chunk, indexed: list[str]) -> list[tuple[str, int]]:
    """(record id, block) of every vector point of the chunk: about points_per_record per indexed record. Empty when the spec has no vectors."""
    if not w.spec.vectors:
        return []
    mean = w.spec.points_per_record
    r = rnd("pts", w.seed, w.oid, c.name)
    return [(rid, b) for rid in indexed for b in range(max(1, round(r.gauss(mean, 4.5 * mean / 11.6))))]


def vector_batches(w: World, c: Chunk, plan: list[tuple[str, int]], batch: int = 500) -> Iterator[tuple[np.ndarray, list[dict]]]:
    """Yield (vectors float32[n, dim], rows) of <= batch points of ``point_plan``. The vectors are unit-normalised N(0,1) noise with no
    cluster structure: latency, size and index behaviour are meaningful, nearest-neighbour recall is not."""
    import uuid
    nrng = np.random.default_rng(int(h24(w.seed, w.oid, c.name)[:15], 16))
    for i in range(0, len(plan), batch):
        yield _points(w, plan[i:i + batch], nrng, uuid)


def _points(w: World, cur: list[tuple[str, int]], nrng: np.random.Generator, uuid) -> tuple[np.ndarray, list[dict]]:
    terms = w.spec.terms
    v = nrng.standard_normal((len(cur), w.spec.dim), dtype=np.float32)
    v /= np.linalg.norm(v, axis=1, keepdims=True)
    zipf = (VOCAB * nrng.random((len(cur), terms * 2)) ** 4).astype(np.int64)   # skewed to common terms (Zipf-like)
    rows = []
    for k, (rid, b) in enumerate(cur):
        t = list(dict.fromkeys(zipf[k].tolist()))[:terms]
        rows.append({"id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"worldgen/{w.oid}/{rid}/{b}")), "vrid": "v" + rid, "block": f"b{b}",
                     "text": " ".join(f"w{x}" for x in zipf[k][:60].tolist()), "idx": t, "w": nrng.uniform(0.2, 2.0, size=len(t)).round(3).tolist()})
    return v, rows


# ---- the org's shared structure ----------------------------------------------------------------------------------------------

UAR = {"syncState": "COMPLETED", "lastSyncUpdate": T0}


def struct_rows(w: World) -> tuple[dict[str, list[dict]], dict[str, list[dict]]]:
    """(nodes by collection, edges by collection): org, apps, users, groups (nested), record groups, memberships, grants."""
    org = w.oid
    apps = {k: {"id": w.app(k), "orgId": org, "name": APP_META[k][1], "type": APP_META[k][0], "isActive": True, "vectorMembershipBackfilled": True,
                "appGroup": APP_META[k][1], "scope": "team", "createdAtTimestamp": T0} for k in ("drive", "wiki", "ticket", "code", "kb")}
    kb_apps = [apps["kb"]] + [{**apps["kb"], "id": w.kb_app(k), "name": f"KB {k}"} for k in range(1, w.n_kb)]
    rgs = []
    for c in w.chunks:
        if c.kind == "kb":
            continue
        gt = APP_META[c.kind]
        rg = {"id": c.rg, "orgId": org, "groupName": f"{c.kind} {c.k}", "connectorId": c.app, "connectorName": gt[0], "groupType": gt[2],
              "permissionModel": "RECORD_GROUP_LEVEL", "createdAtTimestamp": T0}
        if c.kind == "drive" and c.k % 2 == 1:      # half of the drives are walked up the folder chain (inheritance breaks bite), the rest are group-level
            del rg["permissionModel"]
        rgs.append(rg)
    nodes = {"organizations": [{"id": org, "accountType": "enterprise", "name": f"worldgen {w.tag}", "isActive": True}],
             "apps": [a for a in apps.values() if a["id"] != w.app("kb")] + kb_apps, "recordGroups": rgs,
             "users": [{"id": f"u{i}", "userId": f"uid-{w.tag}-{i}", "orgId": org, "email": f"u{i}@{w.tag}.example", "isActive": True} for i in range(w.U)],
             "groups": [{"id": f"g{i}", "orgId": org, "name": f"group {i}", "externalGroupId": f"eg{i}", "connectorId": apps["drive"]["id"]} for i in range(w.G)]}
    E: dict[str, list[dict]] = {"belongsTo": [], "userAppRelation": [], "permission": [], "nodeRelations": []}
    for u in range(w.U):
        E["belongsTo"].append({"from_id": f"u{u}", "from_collection": "users", "to_id": org, "to_collection": "organizations", "entityType": "ORGANIZATION"})
        for k in ("drive", "wiki", "ticket", "code"):
            E["userAppRelation"].append({"from_id": f"u{u}", "from_collection": "users", "to_id": w.app(k), "to_collection": "apps", **UAR})
        for g in w.user_groups(u):
            E["permission"].append(_perm(f"u{u}", "users", f"g{g}", "groups"))
        for k in range(w.n_kb):
            if w.kb_member(u, k):
                E["permission"].append({**_perm(f"u{u}", "users", w.kb_app(k), "apps"), "role": "OWNER" if u % 7 == 0 else "READER"})
                E["userAppRelation"].append({"from_id": f"u{u}", "from_collection": "users", "to_id": w.kb_app(k), "to_collection": "apps", **UAR})
    for g in range(w.G):
        for a in w.ancestors(g)[:1]:      # group-in-group edge (the provider does not walk it; user_groups carries the closure)
            E["permission"].append(_perm(f"g{g}", "groups", f"g{a}", "groups", "GROUP"))
    for c in w.chunks:
        if c.kind == "kb":
            continue
        E["nodeRelations"].append(_rel(c.app, "apps", c.rg, "recordGroups", "PARENT_CHILD"))
        gs, wide = w.rg_grants(c.j)
        for g in gs:
            E["permission"].append(_perm(f"g{g}", "groups", c.rg, "recordGroups", "GROUP"))
        if wide:
            E["permission"].append(_perm(org, "organizations", c.rg, "recordGroups", "ORGANIZATION"))
    return nodes, E
