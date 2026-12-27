"""An in-memory graph for the explorer's unit tests: one org's nodes and edges, the explorer_* reads over them."""
from __future__ import annotations

from typing import Any


class FakeGraph:
    def __init__(self, nodes: dict[str, dict[str, dict]], edges: list[tuple[str, str, str, str]]) -> None:
        self.nodes = nodes                      # {collection: {id: doc}}
        self.edges = edges                      # (edge collection, "coll/id" from, "coll/id" to, key)
        self.fail: BaseException | None = None
        self.calls: list[tuple[str, dict]] = []

    def _check(self, name: str, **kw: Any) -> None:  # noqa: ANN401
        self.calls.append((name, kw))
        if self.fail:
            raise self.fail

    async def explorer_collection_counts(self, org_id: str, *, cap: int) -> dict:
        self._check("counts", cap=cap)
        edges: dict[str, int] = {}
        for c, *_ in self.edges:
            edges[c] = min(edges.get(c, 0) + 1, cap)
        return {"nodes": {c: min(len(d), cap) for c, d in self.nodes.items() if d}, "edges": edges}

    async def explorer_find_nodes(self, org_id: str, collection: str, *, field: str | None = None, op: str = "eq",
                                  value: str | None = None, limit: int = 50, after: str | None = None) -> list:
        self._check("find", collection=collection, field=field, op=op, value=value, limit=limit, after=after)
        out = []
        for nid in sorted(self.nodes.get(collection, {})):
            doc = {**self.nodes[collection][nid], "id": nid}
            if after is not None and nid <= after:
                continue
            if field is not None:
                v = str(doc.get(field, ""))
                if not {"eq": v == value, "prefix": v.startswith(value), "contains": value.lower() in v.lower()}[op]:
                    continue
            out.append(doc)
        return out[:limit]

    async def explorer_edge_counts(self, org_id: str, collection: str, node_id: str, *, cap: int) -> list:
        self._check("edge_counts", collection=collection, node_id=node_id, cap=cap)
        me, got = f"{collection}/{node_id}", {}
        for c, f, t, _ in self.edges:
            for d, end in (("out", f), ("in", t)):
                if end == me:
                    got[(c, d)] = min(got.get((c, d), 0) + 1, cap)
        return [{"edgeCollection": c, "direction": d, "count": n} for (c, d), n in sorted(got.items())]

    async def explorer_neighbours(self, org_id: str, collection: str, node_id: str, *, edge_collection: str, direction: str,
                                  limit: int = 100, after: list | None = None) -> list:
        self._check("neighbours", collection=collection, node_id=node_id, edge_collection=edge_collection, direction=direction,
                    limit=limit, after=after)
        me, items = f"{collection}/{node_id}", []
        for c, f, t, k in self.edges:
            near, far = (f, t) if direction == "out" else (t, f)
            if c != edge_collection or near != me:
                continue
            fc, fi = far.split("/", 1)
            items.append({"edge": {"collection": c, "from": f, "to": t, "key": k, "props": {"role": "READER", "token": "x"}},
                          "node": {"collection": fc, "id": fi, "doc": self.nodes.get(fc, {}).get(fi)}, "cursor": [fi, fc, k]})
        items.sort(key=lambda it: it["cursor"])
        if after:
            items = [it for it in items if it["cursor"] > list(after)]
        return items[:limit]


def world() -> FakeGraph:
    users = {f"u{i:03d}": {"fullName": f"User {i}", "email": f"u{i}@example.com", "accessToken": "secret"} for i in range(250)}
    return FakeGraph(
        {"users": users, "records": {"r1": {"recordName": "Plan.pdf", "orgId": "o1"}}, "files": {}},
        [("permission", f"users/{u}", "records/r1", "") for u in users] + [("isOfType", "records/r1", "files/gone", "")],
    )
