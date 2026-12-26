"""An in-memory graph store with the reads and writes the record-index projector uses, for its unit tests.

It keeps the rules the real stores keep (``tests/integration/graph_db/test_projection_feed_real_backends.py`` holds them
to it): every record write bumps ``attrRev`` and sets ``changedAt`` from the store's clock, a hard delete leaves a
deletion-log row, and a resolved-values write moves neither and is refused at a moved ``attrRev`` or a lower fence.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from app.services.graph_db import attr_rev


@dataclass
class ProjectionGraph:
    org_id: str
    now_ms: int = 1_766_000_000_000
    records: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: ``{key: {"rv_*": ..., "rvFence": int, "rvHash": str}}``
    rv: dict[str, dict[str, Any]] = field(default_factory=dict)
    log: list[dict[str, Any]] = field(default_factory=list)
    rv_writes: int = 0
    #: Raised by the next call of the named method, then cleared.
    fail_next: dict[str, Exception] = field(default_factory=dict)
    #: The org node's ``isActive``; None: the org has no node.
    org_active: bool | None = True

    def _tick(self) -> int:
        self.now_ms += 1
        return self.now_ms

    def _maybe_fail(self, name: str) -> None:
        if (exc := self.fail_next.pop(name, None)) is not None:
            raise exc

    # writes the tests drive ------------------------------------------------------------------------------------------

    def put(self, key: str, connector_id: str, *, bump: bool = True, **fields: Any) -> dict[str, Any]:  # noqa: ANN401
        """Create or update a record. ``bump=False`` writes as a release before the switch did: no ``attrRev``, no
        ``changedAt``."""
        node = self.records.setdefault(key, {"_key": key, "orgId": self.org_id, "connectorId": connector_id,
                                             "recordName": key, "recordType": "TICKET", "connectorName": "JIRA",
                                             "isDeleted": False})
        for name, value in fields.items():
            node[name] = json.dumps(value) if name in attr_rev.CLAIM_FIELDS[:3] and isinstance(value, dict) else value
        if bump:
            node["attrRev"] = int(node.get("attrRev") or 0) + 1
            node["changedAt"] = self._tick()
        return node

    def delete(self, *keys: str) -> None:
        at = self._tick()
        for key in keys:
            node = self.records.pop(key)
            self.rv.pop(key, None)
            self.log.append({"orgId": self.org_id, "scope": "node", "coll": "records",
                             "connectorId": node["connectorId"], "nodeId": key, "deletedAt": at,
                             "rowId": str(len(self.log) + 1)})

    def purge_connector(self, connector_id: str) -> None:
        at = self._tick()
        for key in [k for k, n in self.records.items() if n["connectorId"] == connector_id]:
            self.records.pop(key)
            self.rv.pop(key, None)
        self.log.append({"orgId": self.org_id, "scope": "connector", "coll": None, "connectorId": connector_id,
                         "nodeId": None, "deletedAt": at, "rowId": str(len(self.log) + 1)})

    def delete_app(self, connector_id: str) -> None:
        """Remove an app node alone, as a statement deleting it does: one node row of ``apps``, named by the app's id."""
        self.log.append({"orgId": self.org_id, "scope": "node", "coll": "apps", "connectorId": connector_id,
                         "nodeId": connector_id, "deletedAt": self._tick(), "rowId": str(len(self.log) + 1)})

    # the provider methods the projector calls ----------------------------------------------------------------------

    async def get_records_changed_since(self, org_id: str, connector_id: str, *, since_ms: int,
                                        after: tuple[int, str] | None, limit: int) -> list[dict[str, Any]]:
        self._maybe_fail("get_records_changed_since")
        rows = sorted((n["changedAt"], k) for k, n in self.records.items()
                      if n["connectorId"] == connector_id and n.get("changedAt") is not None
                      and n["changedAt"] >= since_ms)
        if after is not None:
            rows = [r for r in rows if r > tuple(after)]
        return [{"_key": k, "attrRev": self.records[k].get("attrRev"), "changedAt": c} for c, k in rows[:limit]]

    async def get_connector_record_keys(self, org_id: str, connector_id: str, *, after_key: str | None,
                                        limit: int) -> list[dict[str, Any]]:
        self._maybe_fail("get_connector_record_keys")
        keys = sorted(k for k, n in self.records.items() if n["connectorId"] == connector_id
                      and (after_key is None or k > after_key))
        return [{"_key": k, "attrRev": self.records[k].get("attrRev"), "changedAt": self.records[k].get("changedAt")}
                for k in keys[:limit]]

    async def get_nodes_by_field_in(self, collection: str, field_name: str, values: list[str], *,
                                    raise_on_error: bool = False, **_: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        """``records``, or a record's type node (``tickets``), which shares its key; a test gives a record's ticket
        fields as ``put(..., ticket={...})`` under their stored names."""
        assert field_name == "_key" and raise_on_error
        self._maybe_fail("get_nodes_by_field_in")
        if collection == "records":
            return [dict(self.records[k]) for k in values if k in self.records]
        assert collection == "tickets", collection
        return [{"_key": k, **self.records[k]["ticket"]} for k in values
                if k in self.records and isinstance(self.records[k].get("ticket"), dict)]

    async def store_time(self) -> float:
        self._maybe_fail("store_time")
        return self.now_ms / 1000

    async def get_document(self, key: str, collection: str, *, raise_on_error: bool = False) -> dict[str, Any] | None:
        self._maybe_fail("get_document")
        assert collection == "organizations", collection
        if key != self.org_id or self.org_active is None:
            return None
        return {"_key": key, "isActive": self.org_active}

    async def read_deletion_log(self, org_id: str, *, since_ms: int, limit: int,
                                after_row: str | None = None) -> list[dict[str, Any]]:
        self._maybe_fail("read_deletion_log")
        rows = sorted((r for r in self.log if r["deletedAt"] >= since_ms), key=lambda r: (r["deletedAt"], int(r["rowId"])))
        if after_row is not None:
            rows = [r for r in rows if (r["deletedAt"], int(r["rowId"])) > (since_ms, int(after_row))]
        return [dict(r) for r in rows[:limit]]

    async def write_resolved_values(self, org_id: str, rows: Any) -> list[str]:  # noqa: ANN401
        self._maybe_fail("write_resolved_values")
        written = []
        for row in rows:
            node = self.records.get(row.key)
            if node is None or int(node.get("attrRev") or 0) != row.attr_rev:
                continue
            if not attr_rev.rewrites(self.rv.get(row.key), row):
                continue
            self.rv[row.key] = {**row.values, "rvFence": row.fence, "rvHash": row.rv_hash}
            written.append(row.key)
        self.rv_writes += len(written)
        return written

    async def read_resolved_values(self, org_id: str, keys: list[str]) -> dict[str, dict[str, Any]]:
        return {k: dict(self.rv[k]) for k in keys if k in self.rv}

