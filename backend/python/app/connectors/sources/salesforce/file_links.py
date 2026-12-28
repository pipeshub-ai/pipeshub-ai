"""Take out the copy of a file that was removed from a record, when the file itself stays.

PipesHub keeps one FILE record per link of a file to a record (``<document id>-<record
id>``). Removing a file from a record deletes the link only: the file's versions do not
change, so an incremental read of files never sees it, and getDeleted does not list links.
So each incremental sync lists the links of the files PipesHub holds and removes the copies
whose link is gone. A file attached to an email is filed under the email's task, so links
to emails are read through EmailMessage.ActivityId.

Only a complete listing removes anything: a query that fails raises, and nothing is removed.

The same listing says which files are private on the records they are on (``private_readers``). Setting or
clearing that mark, and sharing the file with somebody, need not change the file's own dates either.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Iterable
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.salesforce.steps import FILE_LINKS_SELECT
from app.models.entities import RecordType

if TYPE_CHECKING:
    from logging import Logger

    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.data_store.data_store import DataStoreProvider

RowPages = Callable[[str], AsyncIterator[list[dict[str, Any]]]]

_SF_ID = re.compile(r"^[a-zA-Z0-9]{15}([a-zA-Z0-9]{3})?$")
# Ids per IN list: 300 quoted ids keep a GET query well under Salesforce's 16 KB URI limit.
_IN_BATCH = 300


class SalesforceFileLinks:
    def __init__(
        self,
        rows: RowPages,
        processor: DataSourceEntitiesProcessor,
        data_store_provider: DataStoreProvider,
        connector_id: str,
        logger: Logger,
    ) -> None:
        self._rows = rows
        self._processor = processor
        self._store = data_store_provider
        self._connector_id = connector_id
        self._logger = logger

    async def run(self, *, remove: bool = True) -> dict[str, tuple[str, frozenset[str] | None]]:
        """Take out the copies whose link is gone, unless ``remove`` is off. Returns the document of each copy that is
        still on its record, with its ``private_readers``."""
        stored = await self._stored_copies()
        if not stored:
            return {}
        docs = sorted({doc for doc, _ in stored.values()})
        links = await self._current_links(docs)
        removed = 0
        current: dict[str, tuple[str, frozenset[str] | None]] = {}
        for record_id, (doc, entity) in stored.items():
            if (doc, entity) in links:
                current[record_id] = (doc, self._readers.get(doc))
            elif remove:
                await self._processor.on_record_deleted(record_id=record_id)
                removed += 1
        if removed:
            self._logger.info("Removed %d file copies whose record no longer has the file", removed)
        return current

    @staticmethod
    def private_readers(links: Iterable[dict[str, Any]]) -> frozenset[str] | None:
        """Who reads a file that is private on the records it is on: its owner and the people it was shared with, by the
        first 15 characters of their user id. None when whoever reads such a record reads the file (SharingPrivacy N,
        "Visible to Anyone With Record Access": https://developer.salesforce.com/docs/atlas.en-us.object_reference.meta/
        object_reference/sforce_api_objects_contentdocument.htm). A mark that is not shown counts as private.
        ``links``: all of the file's, as ``FILE_LINKS_SELECT`` reads them."""
        readers: set[str] = set()
        for link in links:
            document = link.get("ContentDocument") or {}
            if document.get("SharingPrivacy") == "N":
                return None
            if (link.get("LinkedEntity") or {}).get("Type") == "User":
                readers.add(str(link.get("LinkedEntityId"))[:15])
            readers.add(str(document.get("OwnerId") or "")[:15])
        return frozenset(readers - {""})

    async def _stored_copies(self) -> dict[str, tuple[str, str]]:
        """record id -> (document id, record id it is filed under), both 15 characters."""
        async with self._store.transaction() as tx_store:
            nodes = await tx_store.get_nodes_by_field_in(
                collection=CollectionNames.RECORDS.value, field="recordType", values=[RecordType.FILE.value],
                raise_on_error=True,
            )
        out: dict[str, tuple[str, str]] = {}
        for node in nodes or []:
            if node.get("connectorId") != self._connector_id or node.get("isDeleted"):
                continue
            doc, _, entity = str(node.get("externalRecordId") or "").partition("-")
            record_id = node.get("id") or node.get("_key")
            if record_id and _SF_ID.match(doc) and _SF_ID.match(entity):
                out[record_id] = (doc[:15], entity[:15])
        return out

    async def _current_links(self, docs: list[str]) -> set[tuple[str, str]]:
        links: set[tuple[str, str]] = set()
        rows_of: dict[str, list[dict[str, Any]]] = defaultdict(list)
        via_email: dict[str, set[str]] = {}
        for start in range(0, len(docs), _IN_BATCH):
            batch = "','".join(docs[start:start + _IN_BATCH])
            async for page in self._rows(f"{FILE_LINKS_SELECT} WHERE ContentDocumentId IN ('{batch}')"):
                for row in page:
                    doc = str(row.get("ContentDocumentId") or "")[:15]
                    entity = str(row.get("LinkedEntityId") or "")
                    if not doc or not entity:
                        continue
                    if ((row.get("LinkedEntity") or {}).get("Type")) == "EmailMessage":
                        via_email.setdefault(entity, set()).add(doc)
                    links.add((doc, entity[:15]))
                    rows_of[doc].append(row)
        self._readers = {doc: self.private_readers(rows) for doc, rows in rows_of.items()}
        emails = sorted(e for e in via_email if _SF_ID.match(e))
        for start in range(0, len(emails), _IN_BATCH):
            batch = "','".join(emails[start:start + _IN_BATCH])
            async for page in self._rows(f"SELECT Id, ActivityId FROM EmailMessage WHERE Id IN ('{batch}')"):
                for row in page:
                    task = str(row.get("ActivityId") or "")[:15]
                    for doc in via_email.get(str(row.get("Id") or ""), set()):
                        if task:
                            links.add((doc, task))
        return links
