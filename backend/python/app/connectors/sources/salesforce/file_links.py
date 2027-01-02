"""Take out the copy of a file that was removed from a record, when the file itself stays.

PipesHub keeps one FILE record per link of a file to a record (``<document id>-<record
id>``). Removing a file from a record deletes the link only: the file's versions do not
change, so an incremental read of files never sees it, and getDeleted does not list links.
So each incremental sync lists the links of the files PipesHub holds and removes the copies
whose link is gone. A file attached to an email is filed under the email's task, so links
to emails are read through EmailMessage.ActivityId. What the file step has just seen on its
record (``FilesSeen``) is not asked again, except who a private file is shared with.

Only a complete listing removes anything: a query that fails raises, and nothing is removed.
Nor is a copy Salesforce says nothing about, as it does not show its record or any emails.

The same listing says which files are private on the records they are on (``private_readers``), and which
are for internal users only. Setting or clearing either, and sharing the file with somebody, need not change
the file's own dates.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
)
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
    from app.connectors.sources.salesforce.record_files import FilesSeen

Row = dict[str, Any]
RowPages = Callable[[str], AsyncIterator[list[Row]]]
# A document and the record a copy of it is filed under, both 15 characters.
Copy = tuple[str, str]

_SF_ID = re.compile(r"^[a-zA-Z0-9]{15}([a-zA-Z0-9]{3})?$")
# What the id of every Salesforce user starts with.
_PERSON = "005"
# Ids per IN list: 300 quoted ids keep a GET query well under Salesforce's 16 KB URI limit.
_IN_BATCH = 300


class SalesforceFileLinks:
    def __init__(
        self,
        rows: RowPages,
        emails: RowPages,
        hides_internal: Callable[[], Awaitable[bool]],
        open_copies: Callable[[Collection[str]], Awaitable[set[str]]],
        on_unchecked: Callable[[set[str]], None],
        processor: DataSourceEntitiesProcessor,
        data_store_provider: DataStoreProvider,
        connector_id: str,
        logger: Logger,
        seen: FilesSeen,
        shows_files_of: Callable[[str], Awaitable[bool]] | None = None,
        keeps_file_on: Callable[[str], Awaitable[bool]] | None = None,
    ) -> None:
        """``rows``: raises when it cannot give all there is. ``emails``: gives none when Salesforce refuses them.
        ``hides_internal``: whether files for internal users only are open to nobody. ``open_copies``: those of these
        records that take their access from above. ``on_unchecked``: told which copies were kept because Salesforce says
        nothing about them. ``shows_files_of``: whether Salesforce shows the connected user which files are on a record
        (None: on each); otherwise one that is missing may still be on it. ``keeps_file_on``: whether the access to a
        file that is missing on a record stays as it is stored, as the connected user is the one who changed."""
        self._rows = rows
        self._emails = emails
        self._hides_internal = hides_internal
        self._open_copies = open_copies
        self._on_unchecked = on_unchecked
        self._processor = processor
        self._store = data_store_provider
        self._connector_id = connector_id
        self._logger = logger
        self._seen = seen
        self._shows_files_of = shows_files_of
        self._keeps_file_on = keeps_file_on
        # The copies ``run`` found on their record.
        self.on_record: set[str] = set()

    async def run(self, *, remove: bool = True) -> dict[str, tuple[str, frozenset[str] | None]]:
        """Take out the copies whose link is gone, unless ``remove`` is off. Returns the document of each copy that is
        still on its record, and who reads it: its ``private_readers``, nobody while it is for internal users only and
        those are hidden, or None for whoever reads the record. Of the other copies only those that have to be closed are
        among them, and none that a full sync left out: writing its access would put it back."""
        stored = await self._stored_copies()
        if not stored:
            return {}
        seen = self._seen
        on_record = stored.keys() - seen.unlisted - seen.unknown if seen.unlisted is not None else frozenset()
        links = await self._current_links(sorted({
            doc for record_id, (doc, _) in stored.items() if record_id not in on_record or doc in seen.private
        }))
        removed = 0
        current: set[str] = set()
        unknown: set[str] = set()
        missing: set[str] = set()
        for record_id, copy in stored.items():
            if record_id in on_record or copy in links:
                current.add(record_id)
            elif record_id in seen.unknown:
                unknown.add(record_id)
            elif remove and (self._shows_files_of is None or await self._shows_files_of(copy[1])):
                await self._processor.on_record_deleted(record_id=record_id)
                removed += 1
            else:
                missing.add(record_id)
        if removed:
            self._logger.info("Removed %d file copies whose record no longer has the file", removed)
        async with self._store.transaction() as tx_store:
            linked = set(await tx_store.filter_linked_record_ids([*current, *unknown, *missing]))
        if remove and (unchecked := linked & (unknown - seen.archived)):
            self._on_unchecked(unchecked)
        self.on_record = current
        # Salesforce says nothing about who sees these: they count as files for internal users only.
        unsaid = await self._open_copies([
            record_id for record_id in linked - current
            if self._keeps_file_on is None or not await self._keeps_file_on(stored[record_id][1])
        ])
        out: dict[str, tuple[str, frozenset[str] | None]] = {}
        for record_id in linked:
            copy = stored[record_id]
            readers = None if record_id in missing else self._readers.get(copy[0])
            if readers is None and (record_id in unsaid or copy in self._internal) and await self._hides_internal():
                readers = frozenset()
            if readers is not None or record_id in current:
                out[record_id] = (copy[0], readers)
        return out

    async def open_besides(self, written: Collection[str]) -> bool:
        """Whether a stored copy other than these (external ids) takes its access from its record."""
        ids = (copy_id.partition("-") for copy_id in written)
        done = {(doc[:15], entity[:15]) for doc, _, entity in ids}
        others = [record_id for record_id, copy in (await self._stored_copies()).items() if copy not in done]
        return bool(await self._open_copies(others))

    async def closed(self, over: Callable[[str], bool]) -> dict[str, tuple[str, frozenset[str]]]:
        """The stored copies on a record that is ``over``, as ones that nobody reads, in the form of ``run``."""
        return {
            record_id: (doc, frozenset()) for record_id, (doc, entity) in (await self._stored_copies()).items() if over(entity)
        }

    @staticmethod
    def private_readers(links: Iterable[Row]) -> frozenset[str] | None:
        """Who reads a file that is private on the records it is on: its owner and the people it was shared with, by the
        first 15 characters of their user id. None when whoever reads such a record reads the file (SharingPrivacy N,
        "Visible to Anyone With Record Access": https://developer.salesforce.com/docs/atlas.en-us.object_reference.meta/
        object_reference/sforce_api_objects_contentdocument.htm). A mark that is not shown counts as private, and so does
        one that the links do not show alike: it changed while they were read.
        ``links``: all of the file's, as ``FILE_LINKS_SELECT`` reads them."""
        readers: set[str] = set()
        marks: set[str | None] = set()
        for link in links:
            document = link.get("ContentDocument") or {}
            marks.add(document.get("SharingPrivacy"))
            # By the id: what it stands for is left empty where the connected account does not see that person.
            if str(link.get("LinkedEntityId")).startswith(_PERSON):
                readers.add(str(link.get("LinkedEntityId"))[:15])
            readers.add(str(document.get("OwnerId") or "")[:15])
        return None if marks == {"N"} else frozenset(readers - {""})

    @staticmethod
    def internal_copies(links: Iterable[Row], task_of: Mapping[str, str]) -> set[Copy]:
        """The copies external users do not see in Salesforce: those with a link that is not for all users, or does not say
        so. ``task_of``: the task of each email the links name."""
        found: set[Copy] = set()
        for link in links:
            if link.get("Visibility") != "AllUsers":
                entity = str(link.get("LinkedEntityId") or "")
                found.add((str(link.get("ContentDocumentId") or "")[:15], task_of.get(entity, entity)[:15]))
        return found

    async def _stored_copies(self) -> dict[str, Copy]:
        """The stored copies by record id."""
        async with self._store.transaction() as tx_store:
            nodes = await tx_store.get_nodes_by_field_in(
                collection=CollectionNames.RECORDS.value, field="recordType", values=[RecordType.FILE.value],
                raise_on_error=True,
            )
        out: dict[str, Copy] = {}
        for node in nodes or []:
            if node.get("connectorId") != self._connector_id or node.get("isDeleted"):
                continue
            doc, _, entity = str(node.get("externalRecordId") or "").partition("-")
            record_id = node.get("id") or node.get("_key")
            if record_id and _SF_ID.match(doc) and _SF_ID.match(entity):
                out[record_id] = (doc[:15], entity[:15])
        return out

    async def _current_links(self, docs: list[str]) -> set[Copy]:
        links: set[Copy] = set()
        # Salesforce may not list another person's private file by its document: what its records showed counts too.
        rows_of: defaultdict[str, list[Row]] = defaultdict(list)
        for doc, rows in self._seen.private.items():
            rows_of[doc] += rows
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
        task_of: dict[str, str] = {}
        for start in range(0, len(emails), _IN_BATCH):
            batch = "','".join(emails[start:start + _IN_BATCH])
            async for page in self._emails(f"SELECT Id, ActivityId FROM EmailMessage WHERE Id IN ('{batch}')"):
                task_of.update({str(row.get("Id") or ""): str(row.get("ActivityId") or "") for row in page})
        for email, task in task_of.items():
            links.update((doc, task[:15]) for doc in via_email.get(email, ()))
        self._internal = self._seen.internal | self.internal_copies(
            (row for rows in rows_of.values() for row in rows), task_of)
        return links
