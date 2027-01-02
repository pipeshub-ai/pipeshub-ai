"""Find the files to read by the records they are on, as the list of files does not say enough.

Salesforce leaves the files of other people out of that list unless the connected user has the Query All Files permission:
https://developer.salesforce.com/docs/platform/object-reference/references/standard-objects/object-contentdocument.html
And a file that is attached to one more record, renamed, or moved by a merge of two accounts has no new version, so a read
by date never comes to it. The links of a record do name every file on it, whoever added it.

So each sync asks for the links of all the records PipesHub holds, many records in one question, and compares them
with the stored copies (one FILE record per link, ``<document id>-<record id>``). Only files that differ are read.

Salesforce answers a question about a record the connected user may not see with no rows and no error. So a copy without a
link is gone only if Salesforce shows its record, or says that it was deleted; otherwise it is ``FilesSeen.unknown``.

A link also says in ``Visibility`` who sees the file through its record. A file for internal users only is not open to
external users.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.salesforce.rows import _sanitize_soql_ids_batch
from app.connectors.sources.salesforce.soql_fields import id_batches, query_bytes
from app.connectors.sources.salesforce.steps import FILE_LINKS_SELECT
from app.connectors.sources.salesforce.sync_notices import QUERY_ALL_FILES
from app.models.entities import RecordGroupType, RecordType
from app.services.graph_db.common.record_visibility import in_connector_trash

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
    from logging import Logger

    from app.connectors.core.base.data_store.data_store import (
        DataStoreProvider,
        TransactionStore,
    )

    RowsOfAll = Callable[[list[str]], AsyncIterator[list[dict[str, Any]]]]

Row = dict[str, Any]

# The records one question names, and the files handed on at once. A question to our own store names more.
_AT_ONCE = 500
_STORED_AT_ONCE = 5_000
_RECORD_FIELDS = ["_key", "externalRecordId", "isDeleted"]
_COPY_FIELDS = [*_RECORD_FIELDS, "externalGroupId", "externalRevisionId", "recordName", "reason", "deleteSource"]
_OBJECTS = {RecordType.DEAL: "Opportunity", RecordType.CASE: "Case", RecordType.TASK: "Task"}
# Salesforce keeps notes and web links as files without a content anybody could read here.
_NO_FILE = frozenset({"SNOTE", "LINK"})


@dataclass
class FoundFile:
    """A file to read."""

    # Its links to the records it was found on, as FILE_LINKS_SELECT reads them; one to an email is one to the email's task.
    links: list[Row] = field(default_factory=list)
    # Its stored copies that a full sync left out, by external id: to be written again also when nothing about them changed.
    left_out: set[str] = field(default_factory=set)


@dataclass
class FilesSeen:
    """What the file step saw, for the steps after it that take out copies and settle who reads them."""

    # The links of each file that is private, or does not say so, by the first 15 characters of its id. Empty on a full sync.
    private: defaultdict[str, list[Row]] = field(default_factory=lambda: defaultdict(list))
    # The copies with a link for internal users only, by document and record (15 characters each), while those are hidden.
    internal: set[tuple[str, str]] = field(default_factory=set)
    # The stored copies whose file is not on their record any more, by record id. None until all links were read.
    unlisted: set[str] | None = None
    # Those Salesforce says nothing about, as it does not show their record or the emails of their task (any more).
    unknown: set[str] = field(default_factory=set)
    # Those of them on a task Salesforce has archived: that is nothing anybody could change, so nobody is told.
    archived: set[str] = field(default_factory=set)
    # Those of them that may have come by an email although Salesforce never showed one.
    unsure: set[str] = field(default_factory=set)
    # Whether Salesforce says which emails there are. None: it was not asked.
    emails: bool | None = None
    # The copies (record ids) this sync wrote because their record moved.
    moved: set[str] = field(default_factory=set)
    # Who the readers of private files are here, as far as somebody asked (_people_of): the address and id of each by the
    # first 15 characters of the id, None for one nobody here is.
    people: dict[str, tuple[str, str] | None] = field(default_factory=dict)


def file_name(title: str | None, extension: str | None) -> str | None:
    """A file's name as Salesforce shows it: the title, which mostly lacks the extension. None without a title."""
    if title and extension and not title.lower().endswith(f".{extension.lower()}"):
        return f"{title}.{extension}"
    return title or None


class SalesforceRecordFiles:
    """One walk over the records PipesHub holds: ``to_read``, and once that ran to its end ``refused``."""

    def __init__(
        self,
        rows: RowsOfAll,
        emails: RowsOfAll,
        deleted_too: RowsOfAll,
        hides_internal: Callable[[], Awaitable[bool]],
        data_store_provider: DataStoreProvider,
        connector_id: str,
        logger: Logger,
        *,
        seen: FilesSeen,
        written: set[str] | None,
        past_filter: Mapping[str, str],
        emails_noted: Mapping[str, Any],
        out_of_sight: Callable[[str], bool] = lambda _record: False,
    ) -> None:
        """``rows``, ``emails``, ``deleted_too``: answer all the queries they get, the second those about emails, the third
        with deleted rows. ``hides_internal``: whether files for internal users only are open to nobody. ``seen`` is filled
        in. ``written``: on a full sync, the external ids of all it has written so far. Its files hang on those records
        only, and it writes every copy. ``past_filter``: the version of each account's file the date filter left out, by
        the external id its copy would have. ``emails_noted``: what an earlier sync noted of ``emails_note``.
        ``out_of_sight``: whether the connected user is known not to see this record. It may not be allowed to ask about it at all."""
        self._ask = rows
        self._ask_emails = emails
        self._ask_deleted_too = deleted_too
        self._hides_internal = hides_internal
        self._store = data_store_provider
        self._connector_id = connector_id
        self._logger = logger
        self._seen = seen
        self._written = written
        self._past_filter = past_filter
        # Salesforce answers in an org without emails as it does where it hides them from the connected user. Where it never
        # showed any, only the copies that were missing the first time can have come by one. And that only until a full sync:
        # by then the admins were told to run one (NO_EMAILS). None: each copy on a task can.
        self._emails_shown = emails_noted.get("read")
        self._may_be_mailed = None
        if self._emails_shown is False:
            self._may_be_mailed = [] if written is not None else emails_noted.get("unsure") or []
        self._out_of_sight = out_of_sight
        self._left_out: set[str] = set()
        # The object of each stored record that is not deleted, by external id.
        self._live: dict[str, str] = {}
        # Whether a copy is listed whose content Salesforce refused for want of Query All Files.
        self.refused = False

    async def to_read(self) -> AsyncIterator[dict[str, FoundFile]]:
        """The files with a copy that is missing or out of date, by document id, at most 500 at once."""
        held, tasks, copies = await self._held()
        unlisted = set(copies)
        found: defaultdict[str, FoundFile] = defaultdict(FoundFile)
        # Also the records of the copies that are in no place, as a date filter leaves them: a copy whose file is still on
        # its record is kept, and not read again when the record comes back.
        records = dict.fromkeys([
            *held, *(copy_id.partition("-")[2] for copy_id, copy in copies.items() if not copy.get("isDeleted")),
        ])
        records.pop("", None)
        async for link in self._links(list(records), [task for task in tasks if task in records]):
            doc, record = link.get("ContentDocumentId"), link.get("LinkedEntityId")
            if not doc:
                continue
            copy_id = f"{doc}-{record}"
            unlisted.discard(copy_id)
            document = link.get("ContentDocument") or {}
            private = document.get("SharingPrivacy") != "N"
            if private and self._written is None:
                self._seen.private[doc[:15]].append(link)
            copy = copies.get(copy_id)
            stored = copy is not None and not copy.get("isDeleted")
            wanted = (
                record in held
                and (stored or document.get("FileType") not in _NO_FILE)
                and not self._up_to_date(copy_id, copy, document)
            )
            if (stored or wanted) and not private and link.get("Visibility") != "AllUsers" and await self._hides_internal():
                self._seen.internal.add((doc[:15], record[:15]))
                wanted = wanted and stored      # a new copy would be closed: it need not be read at all
            if not wanted:
                continue
            found[doc].links.append(link)
            if copy_id in self._left_out:
                found[doc].left_out.add(copy_id)
            if len(found) == _AT_ONCE:
                yield dict(found)
                found.clear()
        if found:
            yield dict(found)
        unknown = await self._unknown({
            copy_id: copies[copy_id]["_key"] for copy_id in unlisted if not copies[copy_id].get("isDeleted")}, held)
        self._seen.unlisted = {copies[copy_id]["_key"] for copy_id in unlisted} - unknown
        self._seen.unknown = unknown

    def _up_to_date(self, copy_id: str, copy: Row | None, document: Row) -> bool:
        """Whether the file step has nothing to write for this link. What Salesforce does not show is taken as unchanged."""
        version = (document.get("LatestPublishedVersionId") or "")[:15]
        if self._past_filter.get(copy_id) == version:
            return True
        if copy is None:
            return False
        if copy.get("isDeleted"):
            return not in_connector_trash(copy)     # what a person deleted stays deleted
        self.refused |= QUERY_ALL_FILES in (copy.get("reason") or "")
        read = (copy.get("externalRevisionId") or "")[:15]
        name = file_name(document.get("Title"), document.get("FileExtension"))
        record = copy_id.partition("-")[2]
        return (
            copy_id not in self._left_out
            and bool(read)      # without one Salesforce did not show us the file: it may by now
            and version in ("", read)
            and name in (None, copy.get("recordName"))
            # An old version filed those on accounts where nobody reads them.
            and (self._live.get(record) != "Account" or copy.get("externalGroupId") == record)
        )

    async def _unknown(self, missing: dict[str, str], held: set[str]) -> set[str]:
        """Of these stored copies (record ids by external id), whose file was not found on their record, those that may be
        there all the same. A full sync takes out what it did not write; of that, only what can have come by an email
        counts here, while Salesforce does not show the emails."""
        unknown: set[str] = set()
        on: defaultdict[str, defaultdict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
        for copy_id, record_id in missing.items():
            record = copy_id.partition("-")[2]
            sobject = self._live.get(record)
            may_be_mailed = self._may_be_mailed is None or record_id in self._may_be_mailed
            if sobject == "Task" and self._seen.emails is False and may_be_mailed:
                if self._written is None or record in held:
                    unknown.add(record_id)
                    if not self._emails_shown:
                        self._seen.unsure.add(record_id)
            elif sobject and self._written is None:
                if self._out_of_sight(record):
                    unknown.add(record_id)
                else:
                    on[sobject][record].append(record_id)
        questions = [question for sobject, records in on.items() for question in self._questions(
            f"SELECT Id{', IsArchived' if sobject == 'Task' else ''} FROM {sobject} WHERE Id", list(records))]
        shown = {row["Id"]: row.get("IsArchived") async for page in self._ask_deleted_too(questions) for row in page}
        for records in on.values():
            for record, its in records.items():
                # Whether Salesforce gives the links of an archived task is not documented.
                if shown.get(record, True):
                    unknown.update(its)
                if shown.get(record):
                    self._seen.archived.update(its)
        return unknown

    def emails_note(self) -> dict[str, Any]:
        """What to note about emails for the next sync: whether Salesforce ever showed one, and while it did not, the record
        ids of the copies that may have come by one all the same. Nothing more once it did."""
        if self._emails_shown:
            return {}
        if self._seen.emails:
            return {"read": True, "unsure": []}
        return {"read": False, "unsure": sorted(self._seen.unknown) if self._may_be_mailed is None else self._may_be_mailed}

    async def _held(self) -> tuple[set[str], list[str], dict[str, Row]]:
        """The accounts, deals, cases and tasks files hang on; all stored tasks; and the stored copies by external id."""
        async with self._store.transaction() as tx_store:
            accounts = await self._nodes(
                tx_store, CollectionNames.RECORD_GROUPS, ["externalGroupId"], groupType=RecordGroupType.SALESFORCE_ORG.value)
            held = {account["externalGroupId"] for account in accounts}
            self._live = dict.fromkeys(held, "Account")
            tasks: list[str] = []
            for record_type, sobject in _OBJECTS.items():
                nodes = await self._nodes(tx_store, CollectionNames.RECORDS, _RECORD_FIELDS, recordType=record_type.value)
                self._live.update((node["externalRecordId"], sobject) for node in nodes if not node.get("isDeleted"))
                # The file step files nothing under a record that is deleted or that a full sync left out.
                held |= await self._in_place(tx_store, nodes)
                if record_type is RecordType.TASK:
                    tasks = [node["externalRecordId"] for node in nodes]
            files = await self._nodes(tx_store, CollectionNames.RECORDS, _COPY_FIELDS, recordType=RecordType.FILE.value)
            copies = {node["externalRecordId"]: node for node in files}
            self._left_out = copies.keys() - await self._in_place(tx_store, files)
        return held, tasks, copies

    async def _in_place(self, tx_store: TransactionStore, nodes: list[Row]) -> set[str]:
        """The external ids of those that are neither deleted nor left out by a full sync."""
        live = {node["externalRecordId"]: node["_key"] for node in nodes if not node.get("isDeleted")}
        if self._written is not None:
            return live.keys() & self._written
        ids = list(live.values())
        linked: set[str] = set()
        for start in range(0, len(ids), _STORED_AT_ONCE):
            linked.update(await tx_store.filter_linked_record_ids(ids[start:start + _STORED_AT_ONCE]))
        return {external_id for external_id, record_id in live.items() if record_id in linked}

    async def _nodes(self, tx_store: TransactionStore, collection: CollectionNames, fields: list[str], **kind: str) -> list[Row]:
        return await tx_store.get_nodes_by_filters(
            collection=collection.value, filters={"connectorId": self._connector_id, **kind}, return_fields=fields,
            raise_on_error=True,
        )

    async def _links(self, records: list[str], tasks: list[str]) -> AsyncIterator[Row]:
        async for page in self._ask(self._questions(f"{FILE_LINKS_SELECT} WHERE LinkedEntityId", records)):
            for link in page:
                yield link
        # A file that came with an email is linked to the email alone, and filed under the email's task.
        task_of: dict[str, str] = {}
        async for page in self._ask_emails(self._questions("SELECT Id, ActivityId FROM EmailMessage WHERE ActivityId", tasks)):
            task_of.update({email["Id"]: email["ActivityId"] for email in page})
        if tasks and self._seen.emails is None:
            self._seen.emails = True
        async for page in self._ask(self._questions(f"{FILE_LINKS_SELECT} WHERE LinkedEntityId", list(task_of))):
            for link in page:
                yield {**link, "LinkedEntityId": task_of.get(link.get("LinkedEntityId")), "LinkedEntity": {"Type": "Task"}}

    def _questions(self, where: str, ids: list[str]) -> list[str]:
        safe = _sanitize_soql_ids_batch(ids, self._logger, "files on records")
        batches = id_batches(query_bytes(f"{where} IN ()"), safe, _AT_ONCE)
        return [f"{where} IN ('" + "','".join(batch) + "')" for batch in batches]
