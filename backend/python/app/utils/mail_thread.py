"""The stored mails of one email thread, in the order they were sent.

They are found by the thread id every mail carries, not by walking the SIBLING links between mails: a mail the reader
cannot open, or one that was deleted or never synced, breaks a chain of links and would hide the mails behind it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NamedTuple

from app.config.constants.arangodb import CollectionNames
from app.utils.chat_helpers import accessible_node_ids

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

# Outlook can file every mail with the same subject in one conversation, so a daily report is a thread that never ends.
# shortcut: past this many mails no thread is listed (putting it in order means reading all of it on every call); page
# it by date if people need to read threads this long.
MAX_THREAD_MAILS = 500


class ThreadMail(NamedTuple):
    id: str
    name: str
    record_type: str
    sender: str
    sent_at: int  # epoch ms; the sync time when the source gave no date
    modified_at: int
    indexing_status: str | None


async def mail_thread(
    graph: IGraphDBProvider, record_id: str, org_id: str, user_id: str, *,
    within: Callable[[list[str]], Awaitable[set[str]]] | None = None,
) -> list[ThreadMail]:
    """The mails of ``record_id``'s thread that the user can open, oldest first, ``record_id`` among them.

    Only mails of the same connector: a second connector on the mailbox holds its own copy of each. Empty for a record
    that is not a mail, and for a thread of more than ``MAX_THREAD_MAILS`` such mails. A graph that cannot answer raises.

    ``within``: of the ids, those the caller may show; asked before one of a mail's two copies is chosen.
    """
    mail = await graph.get_document(record_id, CollectionNames.MAILS.value, raise_on_error=True)
    thread_id = (mail or {}).get("threadId")
    if not thread_id:
        return []
    # A mail does not name its connector, so other connectors' copies are read too. PostgreSQL serves at most 1,000 by index.
    most = 2 * MAX_THREAD_MAILS
    found = await graph.get_documents_paginated(
        CollectionNames.MAILS.value, limit=most, filters={"threadId": thread_id},
        return_fields=["_key", "from", "conversationIndex", "messageIdHeader"], raise_on_error=True,
    )
    if len(found) == most:
        return []
    mails = {m["_key"]: m for m in found}
    records = {r["_key"]: r for r in await graph.get_records_by_record_ids(list(mails), org_id, raise_on_error=True)}
    connector_id = records.get(record_id, {}).get("connectorId")
    own = {key for key, r in records.items() if r.get("connectorId") == connector_id}
    readable = await accessible_node_ids(graph, own, user_id, org_id)
    if record_id not in readable:
        return []
    if within is not None:
        readable = {record_id} | (readable & await within(sorted(readable)))
    if len(readable) > MAX_THREAD_MAILS:
        return []

    def sent_order(key: str) -> tuple[int, int, str]:
        # Two mails can share a second; a reply's conversation index is longer than that of the mail it answers.
        return _date(records[key], "sourceCreatedAt", "createdAt"), len(mails[key].get("conversationIndex") or ""), key

    # Someone who is on their own recipient list has the mail twice, as sent and as received: it is listed once.
    copies: dict[str, str] = {}
    for key in (record_id, *sorted(readable, key=sent_order)):
        copies.setdefault(mails[key].get("messageIdHeader") or key, key)
    return [
        ThreadMail(
            id=key,
            name=records[key].get("recordName") or "",
            record_type=records[key].get("recordType") or "",
            sender=mails[key].get("from") or "",
            sent_at=_date(records[key], "sourceCreatedAt", "createdAt"),
            modified_at=_date(records[key], "sourceLastModified", "updatedAt"),
            indexing_status=records[key].get("indexingStatus"),
        )
        for key in sorted(copies.values(), key=sent_order)
    ]


def _date(record: dict[str, Any], source: str, stored: str) -> int:
    """The source's date, else ours: the date the knowledge hub listing shows for a connector's record."""
    value = record.get(f"{source}Timestamp")
    return int((record.get(f"{stored}Timestamp") if value is None else value) or 0)
