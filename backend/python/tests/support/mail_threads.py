"""Mail threads for tests: stored mails in memory, behind the graph reads that list a thread."""
from __future__ import annotations

from typing import Any

from tests.support.record_access import InMemoryRecordAccess

ORG, USER = "org-1", "user-1"
ROOT = "A" * 32  # a reply's conversation index is longer than that of the mail it answers


class MailGraph:
    """Stored mails, behind the reads ``mail_thread`` makes; the access rule is ``InMemoryRecordAccess``'s."""

    def __init__(self) -> None:
        self.mails: dict[str, dict[str, Any]] = {}
        self.records: dict[str, dict[str, Any]] = {}
        self.access = InMemoryRecordAccess().user(USER, ORG)
        self.access.serve(self)

    def add(self, key: str, sent: int, *, index: str = ROOT, thread: str = "t-1", connector: str = "outlook-1",
            header: str | None = None, readable: bool = True, **record: Any) -> None:  # noqa: ANN401
        self.mails[key] = {"_key": key, "threadId": thread, "from": f"{key}@x.io", "conversationIndex": index,
                           "messageIdHeader": header or f"<{key}>"}
        self.records[key] = {"_key": key, "recordName": f"Mail {key}", "recordType": "MAIL", "connectorId": connector,
                             "sourceCreatedAtTimestamp": sent, "sourceLastModifiedTimestamp": sent + 1, **record}
        self.access.record(key, ORG, **self.records[key])
        if readable:
            self.access.readable(USER, ORG, key)

    async def get_document(self, key: str, collection: str, *, raise_on_error: bool = False) -> dict[str, Any] | None:
        return {"mails": self.mails, "records": self.records}[collection].get(key)

    async def get_documents_paginated(
        self, collection: str, limit: int, filters: dict[str, Any], return_fields: list[str], *, raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        assert collection == "mails"
        found = [m for m in self.mails.values() if all(m[k] == v for k, v in filters.items())]
        return [{field: m[field] for field in return_fields} for m in found[:limit]]

    async def get_records_by_record_ids(
        self, ids: list[str], org_id: str, *, raise_on_error: bool = False,
    ) -> list[dict[str, Any]]:
        return [self.records[i] for i in ids if i in self.records and org_id == ORG]
