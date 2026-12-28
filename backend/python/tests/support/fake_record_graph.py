"""An in-memory graph holding only what the stranded-record sweep reads and writes.

Records by key, read one at a time or a page at a time by equality filters in
key order, and updated field by field; and whether a connector indexed
anything since a time, which the record handler asks before failing a
rate-limited record. Returns copies, as a real store does, so a caller that
mutates what it read does not change what is stored. A null removes the
property, as Neo4j's ``SET +=`` does. Every connector is live.
"""
from __future__ import annotations

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.services.graph_db.conditions import Cond, holds
from app.services.graph_db.interface.graph_db_provider import WaitingRecordPage

__all__ = ["FakeRecordGraph"]


class FakeRecordGraph:
    def __init__(self) -> None:
        self.records: dict[str, dict] = {}
        self.connector_names: dict[str, str] = {}

    def add_queued(self, key: str, connector_id: str, queued_at_ms: int, **fields: object) -> None:
        self.records[key] = {
            "_key": key,
            "connectorId": connector_id,
            "origin": "CONNECTOR",
            "recordName": key,
            "orgId": "org-1",
            "version": 0,
            "indexingStatus": ProgressStatus.QUEUED.value,
            "queuedAtTimestamp": queued_at_ms,
            **fields,
        }

    def mark_indexed(self, key: str, *, at_ms: int | None = None) -> None:
        self.records[key]["indexingStatus"] = ProgressStatus.COMPLETED.value
        if at_ms is not None:
            self.records[key]["lastIndexTimestamp"] = at_ms

    async def has_records_indexed_since(self, connector_id: str, since_ms: int, **_kwargs: object) -> bool:
        return any(
            r["connectorId"] == connector_id
            and r["indexingStatus"] == ProgressStatus.COMPLETED.value
            and (r.get("lastIndexTimestamp") or 0) > since_ms
            for r in self.records.values()
        )

    def still_queued(self) -> list[str]:
        return sorted(
            key for key, record in self.records.items()
            if record["indexingStatus"] == ProgressStatus.QUEUED.value
        )

    async def get_org_apps(self, org_id: str, *, active_only: bool = True, **_kwargs: object) -> list[dict]:
        return [{"_key": c, "isActive": True} for c in sorted({r["connectorId"] for r in self.records.values()})]

    async def get_documents_paginated(
        self,
        collection: str,
        skip: int = 0,
        limit: int = 50,
        filters: dict | None = None,
        sort_field: str | None = None,
        raise_on_error: bool = False,
        after_key: str | None = None,
    ) -> list[dict]:
        if collection == CollectionNames.APPS.value:
            apps = [{"_key": c, "isActive": True} for c in sorted({r["connectorId"] for r in self.records.values()})]
            return [a for a in apps if after_key is None or a["_key"] > after_key][skip:skip + limit]
        assert collection == CollectionNames.RECORDS.value
        matching = sorted(
            (
                r for r in self.records.values()
                if all(r.get(field) == value for field, value in (filters or {}).items())
                and (after_key is None or r["_key"] > after_key)
            ),
            key=lambda r: r["_key"],
        )
        return [dict(r) for r in matching[skip:skip + limit]]

    async def get_waiting_record_page(self, org_id: str, connector_id: str, status: str, after_key: str | None, limit: int, *, count_foreign: bool = True) -> list[dict]:
        """The keyset read of the stranded sweep: the connector's records in ``status`` after the cursor, in key order."""
        matching = sorted(
            (r for r in self.records.values()
             if r["connectorId"] == connector_id and r["indexingStatus"] == status and (not after_key or r["_key"] > after_key)),
            key=lambda r: r["_key"],
        )
        docs = [dict(r) for r in matching[:limit]]
        # like ArangoDB: a row whose marker (waitingMarker) is not true lacks it
        return WaitingRecordPage(docs, rows_read=len(docs), last_key=docs[-1]["_key"] if docs else None,
                                 unmarked=[d["_key"] for d in docs if d.get("waitingMarker") is not True])

    async def mark_waiting_records(self, org_id: str, rows: list[tuple[str, float]], deferring: tuple[str, ...] | list[str] = ()) -> int:
        written = 0
        for key, clock in rows:
            record = self.records.get(key)
            if record is None or record.get("indexingStatus") not in ("QUEUED", "NOT_STARTED"):
                continue
            queued = record.get("queuedAtTimestamp")
            clock_now = queued if isinstance(queued, (int, float)) and not isinstance(queued, bool) and queued >= 0 else max(0.0, clock)
            record.update(queuedAtTimestamp=clock_now, waitingMarker=True)
            if key in deferring:
                record["deferralPending"] = True
            written += 1
        return written

    async def get_waiting_split_page(self, org_id: str, kind: str, status: str, connector_id: str | None, bound: float, after: tuple[float, str] | None, limit: int):  # noqa: ANN201
        """The seeks of the three kinds of waiting record, by the reference of their contract (tests/support/waiting_split_reference.py)."""
        from tests.support.waiting_split_reference import split_page

        return split_page([{**r, "orgId": r.get("orgId", "org-1")} for r in self.records.values()], org_id, kind, status, connector_id, bound, after, limit)

    async def get_document(self, key: str, collection: str, **_kwargs: object) -> dict | None:
        if collection == CollectionNames.RECORDS.value:
            record = self.records.get(key)
            return dict(record) if record is not None else None
        assert collection == CollectionNames.APPS.value
        return {"_key": key, "isActive": True, "name": self.connector_names.get(key, key)}

    async def update_node_fields_if_match(self, key: str, collection: str, updates: dict, expected: dict, *_args: object, **_kwargs: object) -> bool:
        """The compare-and-set the stores run: the fields apply only while every ``expected`` field still holds (``None`` is absent)."""
        record = self.records.get(key)
        if record is None or any(record.get(name) != value for name, value in expected.items()):
            return False
        return await self.update_node(key, collection, updates)

    async def update_node_fields_if(self, key: str, collection: str, updates: dict, conditions: list[Cond], *_args: object, **_kwargs: object) -> bool:
        """As the stores: the fields apply only while every condition holds."""
        record = self.records.get(key)
        return record is not None and all(holds(cond, record) for cond in conditions) and await self.update_node(key, collection, updates)

    async def update_node(self, key: str, collection: str, fields: dict) -> bool:
        assert collection == CollectionNames.RECORDS.value
        record = self.records[key]
        for name, value in fields.items():
            if value is None:
                record.pop(name, None)
            else:
                record[name] = value
        return True
