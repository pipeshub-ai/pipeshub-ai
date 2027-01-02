"""Mail folder listing, inventory, mail ids, error mapping and run notifications shared by
Outlook Personal and Outlook (team) connectors."""

import asyncio
import contextlib
import functools
import logging
import re
import threading
import weakref
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from datetime import datetime, timezone
from email.utils import parseaddr, quote
from logging import Logger
from typing import Any, NamedTuple

import httpx
from fastapi import HTTPException
from kiota_abstractions.method import Method
from kiota_abstractions.request_information import RequestInformation
from msgraph.generated.models.mail_folder import MailFolder  # type: ignore
from msgraph.generated.models.message import Message  # type: ignore

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.error.stream_errors import (
    map_source_status,
    to_stream_error,
)
from app.connectors.core.base.sync_point.sync_point import (
    generate_record_sync_point_key,
)
from app.connectors.core.registry.filters import SyncFilterKey
from app.connectors.core.sync.run_context import note_unread_parts, unread_parts
from app.connectors.sources.microsoft.common.msgraph_client import RecordUpdate
from app.connectors.sources.microsoft.common.outlook_constants import (
    SHARED_MAILBOX_PREFIX,
    OutlookDefaults,
    OutlookSyncConfig,
    OutlookSyncPointKeys,
    graph_error_status,
    is_expired_delta_link_error,
)
from app.connectors.sources.microsoft.common.sign_in_errors import (
    describe_sign_in_error,
)
from app.models.entities import AppUser, FileRecord, RecordType, SourcePerson
from app.models.mail_fields import (
    RecipientParseTally,
    address_fields,
    mailbox_id_or_none,
)
from app.models.mail_state import MAIL_STATE_PROPERTIES, writes_mail_state
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    is_live_record,
)
from app.services.notification.types import NotificationSeverity, NotificationType
from app.sources.client.microsoft.microsoft import MSGraphClient
from app.sources.client.microsoft.send_safe_middleware import ONE_MAILBOX
from app.sources.client.resilience import ResiliencePolicy
from app.utils.error_class import (
    classify_error,
    failure_reason,
    log_failure,
    log_skipped_part,
)
from app.utils.logging_fields import log_event
from app.utils.time_conversion import datetime_to_epoch_ms

IMMUTABLE_ID_TYPE = "ImmutableId"
_PREFER_IMMUTABLE_IDS = f'IdType="{IMMUTABLE_ID_TYPE}"'
# Any other type: Graph then answers with regular ids, and the hook of ``prefer_immutable_ids`` adds nothing.
_PREFER_REGULAR_IDS = {"Prefer": 'IdType="RestId"'}
_RECORD_SCAN_PAGE_SIZE = 500
_KEPT_RECORDS_PAGE_SIZE = 1000
_DAY_MS = 24 * 60 * 60 * 1000


def _graph_http_session(client: MSGraphClient) -> httpx.AsyncClient:
    """The httpx session under the client's Kiota adapter (a private attribute: fail clearly if a
    Kiota release renames it)."""
    session = getattr(client.get_client().get_ms_graph_service_client().request_adapter, "_http_client", None)
    if session is None:
        raise RuntimeError("The Graph SDK's request adapter has no HTTP session (_http_client); check the kiota-http version")
    return session


def prefer_immutable_ids(client: MSGraphClient) -> MSGraphClient:
    """Ask Graph for immutable ids on every mailbox call ``client`` makes.

    A regular message id changes when the mail moves to another folder; an immutable one
    does not, so a move updates the record instead of deleting and re-indexing it. A hook
    on the client's HTTP session covers every call, nextLink and deltaLink pages included.
    Group calls are left as they are, so stored group post ids never change.
    """
    http_client = _graph_http_session(client)

    async def add_prefer(request: httpx.Request) -> None:
        if "groups" in request.url.path.split("/"):
            return
        prefer = request.headers.get("Prefer")
        if not prefer:
            request.headers["Prefer"] = _PREFER_IMMUTABLE_IDS
        elif "IdType=" not in prefer:
            request.headers["Prefer"] = f"{prefer}, {_PREFER_IMMUTABLE_IDS}"

    http_client.event_hooks["request"].append(add_prefer)
    return client


def pace_graph_calls(client: MSGraphClient, policy: ResiliencePolicy | None) -> MSGraphClient:
    """Take a rate-limit slot from the connector's policy before each Graph call ``client`` sends.
    Retries stay with the SDK's retry handler, below this hook."""
    if policy is not None:
        http_client = _graph_http_session(client)

        async def take_slot(_request: httpx.Request) -> None:
            await policy.acquire()

        http_client.event_hooks["request"].append(take_slot)
    return client


# The mailbox of a mail request: /v1.0/users/{id}/messages/..., /v1.0/me/mailFolders/..., and the
# users('{id}')/mailfolders('{id}') form Graph may use in its links. The SDK doubles some slashes.
_MAILBOX_PATH = re.compile(
    r"^/+[^/]+/+(?:users/+(?P<id>[^/]+)|users\('(?P<quoted>[^']+)'\)|(?P<me>me))/+(?:messages|mailfolders)\b",
    re.IGNORECASE,
)
# (app client id, mailbox) -> its slots, per event loop (an asyncio semaphore belongs to one loop) and
# shared by every connector in the process. Weak values: a mailbox nobody is reading keeps no entry.
_mailbox_slots: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, weakref.WeakValueDictionary[tuple[str, str], asyncio.Semaphore]
] = weakref.WeakKeyDictionary()
_mailbox_slots_lock = threading.Lock()
# Retry-After of this task's last Graph call when it ended in a 429: the data source passes on only the
# error text. Set again by every call, so an earlier call's wait is never read.
_graph_retry_after: ContextVar[str | None] = ContextVar("outlook_graph_retry_after", default=None)


def _request_mailbox(path: str) -> str | None:
    """The mailbox a Graph path reads mail from ("me" for the signed-in user's), None for any other call."""
    match = _MAILBOX_PATH.match(path)
    return (match["id"] or match["quoted"] or match["me"]).lower() if match else None


class _MailboxSlot:
    """One of a mailbox's slots, given back once however often it is released."""

    def __init__(self, slots: asyncio.Semaphore) -> None:
        self._slots: asyncio.Semaphore | None = slots
        self._loop = asyncio.get_running_loop()

    def release(self) -> None:
        slots, self._slots = self._slots, None
        if slots is not None:
            slots.release()

    def release_from_any_thread(self) -> None:
        with contextlib.suppress(RuntimeError):  # the loop is closed, and its slots with it
            self._loop.call_soon_threadsafe(self.release)


async def _take_mailbox_slot(app_id: str, mailbox: str) -> _MailboxSlot | None:
    """Wait for one of the mailbox's slots; None when none came free in time and the call goes without."""
    with _mailbox_slots_lock:
        by_mailbox = _mailbox_slots.setdefault(asyncio.get_running_loop(), weakref.WeakValueDictionary())
        slots = by_mailbox.get((app_id, mailbox))
        if slots is None:
            slots = by_mailbox[(app_id, mailbox)] = asyncio.Semaphore(OutlookSyncConfig.MAX_CALLS_PER_MAILBOX)
    try:
        async with asyncio.timeout(OutlookSyncConfig.MAILBOX_SLOT_WAIT_SECONDS):
            await slots.acquire()
    except TimeoutError:
        return None
    return _MailboxSlot(slots)


class _SlotStream(httpx.AsyncByteStream):
    """A response body that holds its mailbox slot until it is closed, or dropped without being read."""

    def __init__(self, stream: httpx.AsyncByteStream, slot: _MailboxSlot) -> None:
        self._stream = stream
        self._slot = slot
        # A reader that never starts (the client left first) never closes the response.
        weakref.finalize(self, slot.release_from_any_thread).atexit = False

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._stream.__aiter__()

    async def aclose(self) -> None:
        try:
            await self._stream.aclose()
        finally:
            self._slot.release()


def cap_mailbox_calls(client: MSGraphClient, app_id: str, connector_id: str) -> MSGraphClient:
    """Keep the mail calls ``client`` has in flight on one mailbox within what Outlook serves at once.

    A call holds its slot from before it is paced until its body is read or closed, the SDK's retries
    included, so a mailbox that answers 429 holds back only itself. ``app_id`` is the Microsoft app's
    client id: Outlook counts per app and mailbox.
    Shortcuts: the cap is per event loop, and a mailbox read by its address (a shared one) counts apart from the
    same mailbox read by its owner's object id, which only a wider directory permission could match up. So several
    processes, or such a pair, can still exceed it together; the SDK's retries and the indexer's deferral handle
    the 429 that follows.
    """
    app_id = app_id.lower()  # a GUID, saved as each admin typed it
    http_client = _graph_http_session(client)
    send = http_client.send
    # The SDK reads the signed-in user's mail as /users/{oid}, open_graph_stream as /me: one mailbox.
    # Without an object id in the token both are "me", which only this connector's calls may share.
    oid = getattr(client.get_client(), "_user_oid", None)
    own_mailbox = oid.lower() if isinstance(oid, str) and oid != "me" else f"me:{connector_id}"

    async def send_within_cap(request: httpx.Request, *, stream: bool = False, **kwargs: Any) -> httpx.Response:  # noqa: ANN401
        _graph_retry_after.set(None)
        mailbox = _request_mailbox(request.url.path)
        slot = None
        if mailbox is not None:
            request.extensions[ONE_MAILBOX] = True
            slot = await _take_mailbox_slot(app_id, own_mailbox if mailbox == "me" else mailbox)
        try:
            response = await send(request, stream=stream, **kwargs)
            if response.status_code == HttpStatusCode.TOO_MANY_REQUESTS.value:
                _graph_retry_after.set(response.headers.get("Retry-After"))
            if slot is not None and stream and not response.is_closed:
                response.stream = _SlotStream(response.stream, slot)
                slot = None  # the body gives it back
            return response
        finally:
            if slot is not None:
                slot.release()

    http_client.send = send_within_cap  # type: ignore[method-assign]
    return client


async def open_graph_stream(client: MSGraphClient, path: str) -> httpx.Response:
    """GET ``path`` (under the Graph base URL) on the client's own HTTP session, so its sign-in,
    retry handler and hooks apply, and return the response with its body still unread."""
    adapter = client.get_client().get_ms_graph_service_client().request_adapter
    info = RequestInformation(Method.GET)
    info.url = f"{adapter.base_url.rstrip('/')}/{path}"
    request = await adapter.convert_to_native_async(info)
    return await _graph_http_session(client).send(request, stream=True)


async def raise_for_graph_stream(response: httpx.Response, connector: str) -> None:
    """Close a failed stream response and raise its status as a stream error (401 asks to reconnect)."""
    if response.is_success:
        return
    await response.aclose()
    raise map_source_status(
        response.status_code, connector=connector, retry_after=response.headers.get("Retry-After"),
    )


async def iter_graph_stream(response: httpx.Response) -> AsyncGenerator[bytes, None]:
    """The response body in chunks; the response is closed when the reader stops."""
    try:
        async for chunk in response.aiter_bytes(OutlookSyncConfig.ATTACHMENT_CHUNK_SIZE):
            yield chunk
    finally:
        await response.aclose()


# Attached mails and events, and links to cloud files, have no file content to index:
# no parser reads a MIME message, and Graph serves no bytes for a link.
_UNSYNCED_ATTACHMENT_TYPES = {
    "#microsoft.graph.itemAttachment": "an attached mail or event",
    "#microsoft.graph.referenceAttachment": "a link to a cloud file",
}


def mail_sender(recipient: object) -> str:
    """A Graph ``from`` as '"Name" <address>' (the address alone when it has no name), '' when none.

    The name is kept so record_people can label the author; it parses this form, as for Gmail's
    raw From header."""
    email_address = getattr(recipient, "email_address", None)
    address = (getattr(email_address, "address", None) or "").strip()
    if not address:
        return ""
    name = (getattr(email_address, "name", None) or "").strip()
    if not name or name.casefold() == address.casefold():
        return address
    return f'"{quote(name)}" <{address}>'


def mail_author(sender: str | None) -> SourcePerson | None:
    """The author of a mail's attachment: the person who sent the mail (``sender`` as mail_sender makes it)."""
    name, address = parseaddr(sender or "")
    if "@" not in address:
        return None
    return SourcePerson(email=address.strip().lower(), display_name=name or None)


def _graph_address(recipient: object) -> str:
    email_address = getattr(recipient, "email_address", None)
    return (getattr(email_address, "address", None) or "").strip()


def _graph_addresses(recipients: list | None) -> list[str] | None:
    if recipients is None:
        return None
    return [_graph_address(r) for r in recipients]


def mail_core_fields(message: Message, mailbox_id: str | None, tally: RecipientParseTally | None = None) -> dict[str, Any]:
    """The shared mail fields of a Graph message, all from fields the delta read already selects.

    ``from`` is the mailbox the mail was sent from, not ``sender`` (a delegate). ``hasAttachments`` leaves out inline
    attachments, which is the meaning the field keeps for every source. A value Graph did not return stays unknown."""
    fields = address_fields(
        _graph_address(message.from_) or None,
        _graph_addresses(message.to_recipients),
        _graph_addresses(message.cc_recipients),
        tally=tally,
    )
    fields["has_attachments"] = message.has_attachments if isinstance(message.has_attachments, bool) else None
    fields["is_draft"] = message.is_draft if isinstance(message.is_draft, bool) else None
    fields["received_at_timestamp"] = datetime_to_epoch_ms(message.received_date_time)
    fields["mailbox_id"] = mailbox_id_or_none(mailbox_id)
    return fields


# Graph's followupFlagStatus and importance values (learn.microsoft.com/graph/api/resources/followupflag, .../message),
# in the stored form of app.models.mail_state.
_FLAG_STATUSES = {"flagged": "FLAGGED", "complete": "COMPLETE", "notflagged": "NONE"}
_IMPORTANCES = {"high": "HIGH", "normal": "NORMAL", "low": "LOW"}


def _graph_enum(value: object) -> str:
    raw = getattr(value, "value", value)
    return raw.casefold() if isinstance(raw, str) else ""


def mail_state_fields(message: Message) -> dict[str, Any]:
    """A Graph message's own state, from fields the delta read selects. A value Graph did not return, or one outside
    the values it documents, stays unknown; ``NONE`` is a mail read with no flag."""
    return {
        "is_read": message.is_read if isinstance(message.is_read, bool) else None,
        "flag_status": _FLAG_STATUSES.get(_graph_enum(getattr(message.flag, "flag_status", None))),
        "importance": _IMPORTANCES.get(_graph_enum(message.importance)),
    }


def carries_mail_state(record: object) -> bool:
    """Whether ``record`` is a mail whose state was read and goes to the store. Delta lists a stored mail again when its
    read, flag or importance changed, and the stored record cannot show which, so such a mail is written even when its
    content and folder are the same: without a listing of its attachments, and with nothing re-indexed."""
    return writes_mail_state(getattr(record, "connector_name", None)) and any(
        getattr(record, attribute, None) is not None for attribute in MAIL_STATE_PROPERTIES)


def mail_sent_at(message: Message) -> int | None:
    """When the mail was written: sent time, else received time; a draft has only its creation time."""
    return datetime_to_epoch_ms(message.sent_date_time or message.received_date_time or message.created_date_time)


def unsynced_attachment_kind(attachment: object) -> str | None:
    """What ``attachment`` is when it gets no record (it could never be downloaded), else None."""
    return _UNSYNCED_ATTACHMENT_TYPES.get(getattr(attachment, "odata_type", None))


def cap_attachment_indexing(record: FileRecord, logger: Logger) -> None:
    """Keep an attachment over the size cap out of automatic indexing; it still syncs and previews."""
    if (record.size_in_bytes or 0) > OutlookSyncConfig.MAX_INDEXED_ATTACHMENT_BYTES:
        logger.debug(
            f"Attachment '{record.record_name}' ({record.size_in_bytes} bytes) is over the "
            f"{OutlookSyncConfig.MAX_INDEXED_ATTACHMENT_BYTES} byte cap; saved without indexing"
        )
        record.indexing_status = ProgressStatus.AUTO_INDEX_OFF.value


async def _use_regular_links(
    messages: list[Message], regular_page: Awaitable[Any], folder_id: str, logger: Logger,
) -> None:
    """Replace each mail's link by the one in ``regular_page``, the same delta page read with regular ids.

    A permanent id does not say which mailbox a mail is in, so its link opens nothing for the readers of a shared
    mailbox; a regular id does. It changes when the mail moves, which the sync reads as a mail of the new folder,
    link included. A mail not found on that page is handed on without a link, and so is every mail when the page can't be
    read: a stored link then stays (the record processor keeps it), where the permanent id's would replace one that works.
    """
    for message in messages:
        message.web_link = ""
    try:
        page = await regular_page
    except Exception as error:
        log_failure(logger, "outlook.shared_mailbox_links.failed", error, level=logging.WARNING,
                    include_error_text=False, folder_id=folder_id)
        return
    if not page.success:
        status = graph_error_status(page.error)
        log_event(logger, "outlook.shared_mailbox_links.failed", level=logging.WARNING, folder_id=folder_id,
                  status_code=status, error_class=classify_error(status) if status else "unavailable")
        return
    links = {m.change_key: m.web_link for m in page.data.value or [] if m.web_link}
    for message in messages:
        message.web_link = links.get(message.change_key, "")


def _is_removed(message: Message) -> bool:
    return "@removed" in (message.additional_data or {})


def _received_since(message: Message, start: datetime) -> bool:
    """False only for a mail surely received before ``start``: a removal, or a change Graph sends without the
    date, is let through."""
    received = message.received_date_time
    if not isinstance(received, datetime) or _is_removed(message):
        return True
    return (received if received.tzinfo else received.replace(tzinfo=timezone.utc)) >= start


async def read_delta_pages(
    fetch_page: Callable[..., Awaitable[Any]], delta_link: str | None, folder_id: str, logger: Logger,
    *, shared_mailbox: bool = False, received_after: datetime | None = None,
    is_stored: Callable[[str], Awaitable[bool]] | None = None, link_filtered: bool = True,
) -> AsyncGenerator[tuple[list[Message], str | None, bool, bool], None]:
    """A folder's delta one page at a time, as (messages, new delta link, full read, link filtered); the link is
    set on the last page only. ``fetch_page(None)`` starts a full read, ``fetch_page(url)`` follows
    a link. "Full read" means the pages list every mail of the folder, not changes. "Link filtered" says
    whether the new link carries the date filter; pass it back as ``link_filtered`` with that link.

    A page of a ``shared_mailbox`` is read once more for its links (``_use_regular_links``), by
    ``fetch_page(url, headers)``: Graph's delta links work with both kinds of id.

    A saved link Graph reports expired is dropped and the folder read again in full, before any
    page was handed on. Any other failure raises: an empty result would read as "no changes".

    ``received_after`` says ``fetch_page(None)`` filters by that date, and Graph carries the filter into every link
    of that read. Graph may end a filtered round at ``FILTERED_DELTA_CAP`` messages without saying so, whether it
    started the read or continued a link, so a filtered round that reaches it is not trusted: the folder is read
    again in full by ``fetch_page(None, filtered=False)``, and older mail is left out here. That read's link has no
    filter, so no later round on it is cut, and none is read again. The cap is judged only once the round reached
    its delta link: a round that continues a link lists changes that no full read shows again (a removal, an edit
    of older mail), so every page of it is handed on first. An older mail a continued round reports as changed is
    handed on only when ``is_stored``: it may be a live stored mail that was edited or moved here. So is an older mail
    the read of the whole folder lists after that round reported it removed: the caller holds the removal until the
    round ends, and only the relist cancels it. Other older mail of that read is left out without a lookup, unless that
    round already looked it up. Each older mail is looked up at most once per call, and every later listing of it in the
    call (a newer version, or the relist after a removal) follows that answer.
    """
    url = delta_link
    first_page = True
    full_read = delta_link is None
    followed: set[str] = set()
    whole_folder = False  # reading without the filter, after a round that reached the cap
    filtered = received_after is not None and (full_read or link_filtered)
    count = 0
    handed_on: dict[str, str | None] = {}  # id -> change key of the mails a capped full read gave the caller
    unlisted: set[str] = set()  # those of them the read of the whole folder has not listed
    reported_removed: set[str] = set()  # ids a continued round reported removed, which a later relist must cancel
    # Each older mail's is_stored answer, kept for the whole call. Graph may list a mail again at a newer change key
    # in the same read; that version must get the first answer, or it is dropped while the link moves past it.
    older_live: dict[str, bool] = {}

    async def _older_mail_live(message: Message) -> bool:
        if is_stored is None:
            return False
        if message.id in older_live:
            return older_live[message.id]
        if whole_folder:
            if message.id not in reported_removed:
                return False
        elif full_read:
            return False
        live = older_live[message.id] = await is_stored(message.id)
        return live

    while True:
        first_filter = {"filtered": False} if whole_folder and url is None else {}
        response = await fetch_page(url, **first_filter)
        if not response.success:
            if first_page and url and is_expired_delta_link_error(response.error):
                logger.warning(f"Delta link of folder {folder_id} expired; reading the folder again in full: {response.error}")
                url = None
                full_read = True
                filtered = received_after is not None
                continue
            raise Exception(f"Delta query failed: {response.error}")
        first_page = False
        page = response.data
        messages = list(page.value or [])
        count += len(messages)
        if whole_folder:
            unlisted.difference_update(m.id for m in messages)
            messages = [m for m in messages if not m.change_key or handed_on.get(m.id) != m.change_key]
        if received_after is not None and (whole_folder or not full_read):
            messages = [m for m in messages if _received_since(m, received_after) or await _older_mail_live(m)]
        if not full_read:
            reported_removed.update(m.id for m in messages if m.id and _is_removed(m))
        if shared_mailbox and messages:
            await _use_regular_links(messages, fetch_page(url, _PREFER_REGULAR_IDS, **first_filter), folder_id, logger)
        if received_after is not None and full_read and not whole_folder:
            handed_on.update((m.id, m.change_key) for m in messages if m.id and not _is_removed(m))
        if page.odata_next_link:
            if page.odata_next_link in followed:
                raise Exception(f"Graph repeated a delta nextLink for folder {folder_id}")
            followed.add(page.odata_next_link)
            yield messages, None, full_read, filtered
            url = page.odata_next_link
        elif page.odata_delta_link:
            if filtered and count >= OutlookSyncConfig.FILTERED_DELTA_CAP:
                log_event(logger, "outlook.folder_read.filter_cap_reached", folder_id=folder_id, message_count=count,
                          full_read=full_read)
                yield messages, None, full_read, filtered
                unlisted = set(handed_on)
                url, full_read, whole_folder, filtered = None, True, True, False
                followed.clear()
                continue
            # Left the folder between the two reads; a full read reports no removals.
            messages += [Message(id=mail_id, additional_data={"@removed": {"reason": "changed"}}) for mail_id in sorted(unlisted)]
            yield messages, page.odata_delta_link, full_read, filtered
            return
        else:
            raise Exception("Response missing both odata_next_link and odata_delta_link")


async def read_child_folders(
    fetch_page: Callable[[int, int], Awaitable[Any]],
    fetch_next: Callable[[str], Awaitable[Any]],
    parent: MailFolder,
) -> tuple[list[MailFolder], bool]:
    """Every direct child folder of ``parent``, and whether the listing is proven complete.

    The first page is ``fetch_page(top, 0)``; then each @odata.nextLink is followed with
    ``fetch_next(url)``, and only a full page without one falls back to ``fetch_page(top, skip)``.
    Graph pages by offset either way, so a folder deleted between two pages shifts the next one
    out of both: a listing of several pages with fewer folders than the parent's childFolderCount
    is not complete, and no folder may be dropped on it. A single page has no such race, and its
    count may differ for a good reason: childFolderCount includes hidden folders, which the
    listing leaves out (e.g. "Conversation History"). A failure raises.
    """
    parent_name = parent.display_name or OutlookDefaults.UNKNOWN_FOLDER_LABEL
    page_size = OutlookSyncConfig.MAX_FOLDER_PAGE_SIZE
    by_id: dict[str, MailFolder] = {}
    read = 0
    followed: set[str] = set()
    response = await fetch_page(page_size, 0)
    while True:
        if not response.success:
            raise Exception(f"Failed to get child folders for '{parent_name}': {response.error}")
        data = response.data
        page = list(data.value or []) if data else []
        read += len(page)
        new = [f for f in page if f.id and f.id not in by_id]
        if page and not new and by_id:
            raise Exception(f"Graph repeated a childFolders page for '{parent_name}'")
        by_id.update((f.id, f) for f in new)
        next_link = data.odata_next_link if data else None
        if next_link:
            if next_link in followed:
                raise Exception(f"Graph repeated a childFolders nextLink for '{parent_name}'")
            followed.add(next_link)
            response = await fetch_next(next_link)
        elif len(page) >= page_size:
            response = await fetch_page(page_size, read)
        else:
            break
    children = list(by_id.values())
    single_page = not followed and read == len(page)
    return children, single_page or len(children) >= (parent.child_folder_count or 0)


def graph_stream_error(error: Exception, connector: str) -> HTTPException:
    """The stream response for a failed Graph call: a rejected sign-in or a 401 asks to reconnect
    (409), and 403/404/429 keep their meaning. The data source passes on only the error text,
    so the status is read from it, and a 429's Retry-After from the call itself (cap_mailbox_calls)."""
    if describe_sign_in_error(error):
        return map_source_status(HttpStatusCode.UNAUTHORIZED.value, connector=connector)
    status = graph_error_status(error)
    if status is not None:
        return map_source_status(status, connector=connector, retry_after=_graph_retry_after.get())
    return to_stream_error(error, connector=connector)


def sign_in_problem(error: object) -> str | None:
    """What to fix when ``error`` is a failed sign-in or a Graph 401, else None."""
    problem = describe_sign_in_error(error)
    if problem is None and graph_error_status(error) == HttpStatusCode.UNAUTHORIZED.value:
        problem = "Microsoft rejected the connector's sign-in (401). Check the connector's credentials, or sign in again."
    return problem


async def notify_sync_outcome(
    connector: Any,  # noqa: ANN401
    error: BaseException | None,
    skipped: dict[str, int],
    refused_mailboxes: list[str] | None = None,
) -> None:
    """One notification per run: a failed sign-in, a failed run, or what was not synced: the counts
    skipped after errors, and by address the picked shared mailboxes Microsoft refused to open."""
    if error is not None:
        problem = sign_in_problem(error)
        if problem:
            await connector.notify(
                type=NotificationType.CONNECTOR_AUTH_ERROR, severity=NotificationSeverity.ERROR,
                title=connector._notification_title("sign-in failed"), message=problem,
            )
        else:
            # The error text can carry Graph URLs and ids; only its kind goes into the notification.
            status = graph_error_status(error)
            reason = f"Microsoft Graph answered {status}" if status else type(error).__name__
            await connector.notify(
                type=NotificationType.CONNECTOR_SYNC_ERROR, severity=NotificationSeverity.ERROR,
                title=connector._notification_title("sync failed"),
                message=f"The sync stopped with an error ({reason}). Run the sync again; "
                "if it keeps failing, check the connector's configuration and the logs.",
            )
        return
    # A mail is one item of a folder that was read; everything else counted here holds mail nobody read.
    note_unread_parts(sum(count for kind, count in skipped.items() if kind != "mails"))
    parts = []
    counts = [f"{kind} {count}" for kind, count in skipped.items() if count]
    if counts:
        parts.append(f"Skipped after errors: {', '.join(counts)}. They are retried on the next sync.")
    if refused_mailboxes:
        # Every address, not a shortened list: each one is something for the person to check.
        parts.append(
            "Microsoft refused access to these shared mailboxes, or does not know them, so their mail is not "
            f"synced: {', '.join(sorted(set(refused_mailboxes)))}. Check each address, and that you can open the mailbox in Outlook. "
            "If both are right, sign in again on the connector's Authorize tab."
        )
    if parts:
        await connector.notify(
            type=NotificationType.CONNECTOR_SYNC_ERROR, severity=NotificationSeverity.WARNING,
            title=connector._notification_title("some mail was not synced"),
            message=" ".join(parts),
        )


def removed_mail_update(message_id: str) -> RecordUpdate:
    """A mail a folder's delta reported removed; ``_save_folder_link`` deletes it."""
    return RecordUpdate(
        record=None, is_new=False, is_updated=False, is_deleted=True, metadata_changed=False,
        content_changed=False, permissions_changed=False, external_record_id=message_id,
    )


class MailThreadRef(NamedTuple):
    """What thread edges need of a synced mail, kept instead of the whole record."""
    id: str
    thread_id: str | None
    conversation_index: str | None


def mail_thread_ref(record: Any) -> MailThreadRef:  # noqa: ANN401
    return MailThreadRef(record.id, record.thread_id, record.conversation_index)


async def close_graph_client(client: MSGraphClient | None, logger: Logger) -> None:
    """Close a Graph client the connector no longer uses (its sign-in session and HTTP pool)."""
    if client is None:
        return
    try:
        await client.get_client().close()
    except Exception as e:
        logger.debug(f"Closing a Graph client failed: {e}")


def mailbox_log_id(user: AppUser) -> str:
    """The mailbox's source user id for a log line; a shared mailbox's holds its address, so it is not named."""
    source_id = user.source_user_id or ""
    return "(shared mailbox)" if source_id.startswith(SHARED_MAILBOX_PREFIX) else source_id


class OutlookFolderInventoryMixin:
    """Removes folders and mail deleted in Outlook, and mail a full folder read did not see.
    Needs ``email_delta_sync_point``, ``sync_filters``, ``data_entities_processor``,
    ``connector_id`` and ``logger`` on the connector.

    The folder listing reports through two attributes, reset before each listing:
    ``_folder_listing_complete`` (False when a child-folder listing was not proven complete)
    and ``_folders_maybe_present`` (folder ids the listing left out that may still exist).
    ``_hold_folders_maybe_present`` says a full sync keeps the stored ones: true when Graph
    did not resolve a standard folder every mailbox has, not just one this mailbox lacks.
    Mail removals and full folder reads are collected per mailbox and applied once all its
    folders were read; ``_full_sync_incomplete`` tells the full-sync sweep to unlink nothing.
    """

    # The filters that decide which folders are listed.
    FOLDER_FILTER_KEYS: tuple[SyncFilterKey, ...] = ()

    _folder_listing_complete: bool = True
    _folders_maybe_present: frozenset[str] | set[str] = frozenset()
    _hold_folders_maybe_present: bool = False
    _pending_removals: list[Any] | None = None
    _pending_full_reads: list[Any] | None = None
    _full_sync_incomplete: bool = False
    _changes_to_retry: int = 0  # mail changes that failed this run; their folders keep the old delta link

    def _log_sync_end(self, name: str) -> None:
        """The run's last line: a success only when nothing failed, otherwise how much did."""
        counts = [f"{kind} skipped {count}" for kind, count in self._skipped.items() if count]
        refused = len(getattr(self, "_refused_mailboxes", ()))  # only the personal connector has them
        if self._changes_to_retry:
            counts.append(f"mail changes to retry {self._changes_to_retry}")
        if not counts and (unread := unread_parts()):
            counts.append(f"parts not read {unread}")  # on its own: the counts above can name the same parts
        in_part = bool(counts) or self._full_sync_incomplete
        if refused and not in_part:
            # A refusal does not make the run partial: it is stored as succeeded, and a retry would not help.
            self.logger.info("%s sync completed, except for shared mailboxes Microsoft refused: %d", name, refused)
            return
        if refused:
            counts.append(f"shared mailboxes refused {refused}")
        if in_part:
            self.logger.info("%s sync finished in part: %s", name, ", ".join(counts) or "not everything could be read")
        else:
            self.logger.info("%s sync completed successfully", name)

    def _folder_sync_point_key(self, user: AppUser, folder_id: str) -> str:
        """The sync point holding a folder's delta link."""
        return generate_record_sync_point_key(
            RecordType.MAIL.value, OutlookSyncPointKeys.SEGMENT_FOLDERS, f"{user.source_user_id}_{folder_id}"
        )

    def _full_sync_running(self) -> bool:
        running = getattr(self.data_entities_processor, "full_sync_running", None)
        # A processor without the check: assume a full sync, which deletes no unseen mail.
        return bool(running(self.connector_id)) if callable(running) else True

    async def _is_mail_stored(self, message_id: str) -> bool:
        """Whether a mail older than the Received Date start is still live here: stored, out of the trash, and linked
        to its folder. After the start is narrowed, a full sync unlinks such mail but keeps the record when its
        deletion is off, in dry run or stopped at its limit; a change to it must not write it back with its access."""
        stored = await self.data_entities_processor.get_record_by_external_id(
            self.connector_id, message_id, raise_on_error=True,
        )
        if stored is None or not is_live_record(stored):
            return False
        return await self.data_entities_processor.inheritance_when_unreadable(
            CollectionNames.RECORDS.value, stored.id, raise_on_error=True, written_back=False,
        )

    async def _nothing_to_write(self, update: RecordUpdate) -> bool:
        """Whether a stored mail that was read again can be left as it is: same content, same folder (a read or flag change).

        A full sync still writes it, so it counts as seen. So does any sync that finds it without its link to the folder:
        a full sync that was refused the mailbox took that link, and with access back nobody could open the mail without it.
        """
        return (
            not update.is_new and not update.is_updated and not self._full_sync_running()
            and await self.data_entities_processor.inheritance_when_unreadable(
                CollectionNames.RECORDS.value, update.record.id
            )
        )

    async def _folders_listed_before_upgrade(self, user: AppUser, listed: list[MailFolder]) -> set[str]:
        """Folders an earlier version of the connector synced that this one may no longer list."""
        return set()

    async def _drop_missing_user_folders(
        self, user: AppUser, current_folder_ids: set[str], listed: list[MailFolder] | None = None,
    ) -> None:
        """Delete the folders (and their mail) that were listed last run and are gone now.

        Folder listings are not delta queries, so a deleted folder is only visible as an
        absence. The inventory is a sync point, which a full sync clears: a filter change
        therefore never reads as a deletion. A listing not proven complete drops nothing.
        On a mailbox's first inventory outside a full sync (an upgrade), the stored folders
        an earlier version synced and this one no longer lists are dropped. On a full sync that
        holds the folders that may still exist, the stored ones keep their stored subtree.
        """
        if not self._folder_listing_complete:
            self.logger.warning(f"The folder listing of user {mailbox_log_id(user)} was not complete; no folder is removed this run")
            self._full_sync_incomplete = True
            return
        key = generate_record_sync_point_key(
            RecordType.MAIL.value, OutlookSyncPointKeys.SEGMENT_FOLDER_INVENTORY, user.source_user_id
        )
        fingerprint = self._filter_fingerprint(*self.FOLDER_FILTER_KEYS)
        previous = await self.email_delta_sync_point.read_sync_point(key) or {}
        kept: set[str] = set()
        held: set[str] = set()
        gone: set[str] = set()
        if previous.get(OutlookSyncPointKeys.FILTER_FINGERPRINT) == fingerprint:
            previous_ids = set(previous.get(OutlookSyncPointKeys.FOLDER_IDS) or [])
            kept = previous_ids & self._folders_maybe_present
            gone = previous_ids - current_folder_ids - kept
        elif not previous and not self._full_sync_running():
            try:
                candidates = await self._folders_listed_before_upgrade(user, listed or [])
            except Exception as e:
                # The inventory is not saved, so the next run looks again.
                self.logger.warning(f"Could not check user {mailbox_log_id(user)} for folders synced before the upgrade: {failure_reason(e)}")
                return
            for folder_id in candidates - current_folder_ids:
                if await self.data_entities_processor.get_record_group_by_external_id(self.connector_id, folder_id):
                    gone.add(folder_id)
        elif not previous and self._folders_maybe_present and self._hold_folders_maybe_present:
            # Only a full sync gets here (its prep cleared the inventory). Its sweep would unlink
            # the stored mail of these folders, which an incremental run keeps.
            try:
                # A folder listed this run (moved under a parent that did list) is read in full, not held.
                held = {
                    fid for fid in sorted(self._folders_maybe_present - current_folder_ids)
                    if await self._keep_stored_folder_tree(fid)
                }
            except Exception as e:
                self.logger.warning(f"Could not keep the stored folders Graph did not return for {mailbox_log_id(user)}: {failure_reason(e)}")
                kept = set(self._folders_maybe_present)
        if kept:
            # Their mail was not read this run, so a full sync did not see it.
            self.logger.warning(f"Keeping folders {sorted(kept)} of user {mailbox_log_id(user)}: Graph did not return them this run")
            self._full_sync_incomplete = True
        failed: set[str] = set()
        for folder_id in gone:
            self.logger.debug("Folder %s is gone from %s's mailbox; deleting it", folder_id, user.email)
            if not await self._delete_record_group(folder_id):
                failed.add(folder_id)
                continue
            # The folder can come back with the same id (restored, or included again);
            # its old link would then report no mail.
            await self.email_delta_sync_point.delete_sync_point(self._folder_sync_point_key(user, folder_id))
        await self.email_delta_sync_point.update_sync_point(
            key,
            {
                OutlookSyncPointKeys.FOLDER_IDS: sorted(current_folder_ids | kept | held | failed),
                OutlookSyncPointKeys.FILTER_FINGERPRINT: fingerprint,
            },
        )

    async def _keep_stored_folder_tree(self, external_group_id: str) -> bool:
        """Note a stored folder, every folder below it, their records and the group it sits in
        as seen by the full sync in progress, so the unlink after it keeps them as stored.
        Soft-deleted records too. False when the folder is not stored; a lookup that fails raises."""
        processor = self.data_entities_processor
        group = await processor.get_record_group_by_external_id(self.connector_id, external_group_id)
        if group is None:
            return False
        if group.parent_external_group_id:
            # Its records inherit the mailbox grant through it.
            await processor.note_kept_record_group(self.connector_id, group.parent_external_group_id)
        visited = {external_group_id}
        pending = [external_group_id]
        while pending:
            group_id = pending.pop()
            await processor.note_kept_record_group(self.connector_id, group_id)
            after_key: str | None = None
            while True:
                page = await processor.get_records_in_record_group(
                    self.connector_id, group_id, _KEPT_RECORDS_PAGE_SIZE, after_key, visibility=RecordVisibility.ALL,
                )
                processor.note_kept_records(self.connector_id, [record.id for record in page])
                if len(page) < _KEPT_RECORDS_PAGE_SIZE:
                    break
                after_key = page[-1].id
            children = await processor.get_nodes_by_filters(
                CollectionNames.RECORD_GROUPS.value,
                {"connectorId": self.connector_id, "parentExternalGroupId": group_id},
                return_fields=["externalGroupId"],
                raise_on_error=True,
            )
            for child in children:
                child_id = child.get("externalGroupId")
                if child_id and child_id not in visited:
                    visited.add(child_id)
                    pending.append(child_id)
        return True

    async def _delete_record_group(self, external_group_id: str) -> bool:
        """Delete a record group with everything below it. True once it is gone, also when an
        earlier delete (its parent's) already took it; False keeps it for the next run."""
        if await self.data_entities_processor.on_record_group_deleted(
            external_group_id=external_group_id, connector_id=self.connector_id,
        ):
            return True
        if await self.data_entities_processor.get_record_group_by_external_id(self.connector_id, external_group_id) is None:
            return True
        self.logger.warning(f"Deleting record group {external_group_id} failed; it is retried on the next run")
        return False

    def _filter_fingerprint(self, *keys: SyncFilterKey) -> str:
        """The filter values an inventory was taken under.

        A full sync normally clears the inventories on a filter change; if that clearing
        failed, a narrowed filter must still never read as "these were deleted".
        """
        parts = []
        for key in keys:
            flt = self.sync_filters.get(key)
            if flt is None or flt.is_empty():
                parts.append(f"{key.value}=")
            else:
                operator = flt.get_operator()
                parts.append(f"{key.value}={getattr(operator, 'value', operator)}:{flt.get_value()!r}")
        return "|".join(parts)

    def _saved_delta_link(self, sync_point: dict | None) -> str | None:
        """A folder's saved delta link, if it was saved with immutable ids.

        A link (and the mail it read) saved before keeps the old ids and must not be continued
        under the new id type, so that folder is read again in full; the full read's cleanup
        then deletes the mail stored under old ids.

        Under a Received Date start, a link saved before reads went past Graph's cap on a filtered delta may
        continue a round that was cut there: its later rounds list only changes, so the mail left out never
        comes back. The folder is read again in full once, whatever its size, as the mail stored cannot show
        whether it was cut. The full read goes past the cap, so its cleanup sees every mail in the window.

        A link saved before the read selected each mail's state keeps its old ``$select``, so the folder is read again
        in full once: each stored mail is written with its state, and re-indexed only where its content changed.
        """
        if not sync_point or sync_point.get(OutlookSyncPointKeys.ID_TYPE) != IMMUTABLE_ID_TYPE:
            return None
        link = sync_point.get(OutlookSyncPointKeys.DELTA_LINK)
        if link and not sync_point.get(OutlookSyncPointKeys.READ_PAST_FILTER_CAP) and self._received_window_ms()[0] is not None:
            log_event(self.logger, "outlook.folder_read.link_before_cap_fix", folder_id=sync_point.get(OutlookSyncPointKeys.FOLDER_ID))
            return None
        if link and not sync_point.get(OutlookSyncPointKeys.SELECTS_MAIL_STATE):
            log_event(self.logger, "outlook.folder_read.link_before_mail_state", folder_id=sync_point.get(OutlookSyncPointKeys.FOLDER_ID))
            return None
        return link

    async def _save_folder_link(
        self, sync_point_key: str, sync_point_data: dict, folder_id: str, removed_ids: list[str]
    ) -> None:
        """Save a folder's new delta link once the mail it reported removed is deleted.

        Inside a mailbox run the deletes wait for ``_apply_mail_removals``, after every
        folder was read: a mail moved between two synced folders keeps its id, so its record
        must follow it to the new folder whichever of the two is read first.
        """
        save = functools.partial(
            self.email_delta_sync_point.update_sync_point, sync_point_key,
            {**sync_point_data, OutlookSyncPointKeys.ID_TYPE: IMMUTABLE_ID_TYPE, OutlookSyncPointKeys.HELD_BACK_RUNS: 0,
             OutlookSyncPointKeys.READ_PAST_FILTER_CAP: True, OutlookSyncPointKeys.SELECTS_MAIL_STATE: True},
            encrypt_fields=[OutlookSyncPointKeys.ENCRYPT_FIELD_DELTA_LINK],
        )
        pending = self._pending_removals
        if removed_ids and pending is not None:
            pending.append((folder_id, removed_ids, save))
            return
        await self._delete_removed_mail(folder_id, removed_ids)
        await save()

    async def _hold_back_folder_link(
        self, sync_point_key: str, sync_point: dict | None, sync_point_data: dict,
        folder_id: str, removed_ids: list[str], failed_ids: list[str],
    ) -> None:
        """Some mails failed: keep the old link so delta returns them again next run.

        A mail that fails every run would hold the folder back forever (replayed, or read in
        full, each run), so after ``MAX_HELD_BACK_RUNS`` runs in a row the new link is saved
        anyway and the failed mails are counted as skipped.
        """
        self._full_sync_incomplete = True
        held = int((sync_point or {}).get(OutlookSyncPointKeys.HELD_BACK_RUNS) or 0)
        if held >= OutlookSyncConfig.MAX_HELD_BACK_RUNS:
            self.logger.error(
                f"Folder {folder_id}: mails {failed_ids} failed {held + 1} runs in a row; "
                "saving the delta link without them"
            )
            self._skipped["mails"] = self._skipped.get("mails", 0) + len(failed_ids)
            await self._save_folder_link(sync_point_key, sync_point_data, folder_id, removed_ids)
            return
        self.logger.warning(
            f"Folder {folder_id}: {len(failed_ids)} change(s) failed; keeping the delta link to retry them"
        )
        self._changes_to_retry += len(failed_ids)
        await self.email_delta_sync_point.update_sync_point(
            sync_point_key, {OutlookSyncPointKeys.HELD_BACK_RUNS: held + 1},
        )

    async def _note_full_read(self, folder_id: str, seen_ids: set[str]) -> None:
        """A folder was read in full: delete its stored mail the read did not see.

        A full read reports no removals, so mail deleted while a delta link was expired, or
        stored under an old id type, shows only as an absence. Inside a mailbox run this
        waits for ``_apply_mail_removals``, so a mail that moved to another folder this run
        has its record there first.
        """
        if self._full_sync_running():
            # A full sync reads every folder in full; what it did not see is unlinked by its
            # sweep, which a filter change (a narrower date window) must not turn into deletes.
            return
        pending = self._pending_full_reads
        if pending is not None:
            pending.append((folder_id, seen_ids))
            return
        await self._delete_unseen_mail(folder_id, seen_ids)

    async def _apply_mail_removals(self) -> None:
        """Delete the mail each folder's delta reported removed, then save that folder's link;
        then delete the mail each full folder read did not see."""
        pending, self._pending_removals = self._pending_removals or [], None
        for folder_id, removed_ids, save in pending:
            try:
                await self._delete_removed_mail(folder_id, removed_ids)
            except Exception as e:
                # The old link stays, so delta reports these removals again next run.
                log_skipped_part(self.logger, e, f"Deleting mail removed from folder {folder_id} failed; keeping its delta link: {e}")
                self._full_sync_incomplete = True
                continue
            await save()
        full_reads, self._pending_full_reads = self._pending_full_reads or [], None
        for folder_id, seen_ids in full_reads:
            try:
                await self._delete_unseen_mail(folder_id, seen_ids)
            except Exception as e:
                log_skipped_part(self.logger, e, f"Deleting mail no longer in folder {folder_id} failed: {e}")
                self._full_sync_incomplete = True

    async def _delete_removed_mail(self, folder_id: str, removed_ids: list[str]) -> None:
        for message_id in removed_ids:
            stored = await self.data_entities_processor.get_record_by_external_id(self.connector_id, message_id)
            # Gone already, or moved into another synced folder, whose delta moved the record.
            if stored is None or stored.external_record_group_id not in (None, folder_id):
                continue
            self.logger.debug(f"Deleting mail {message_id} and its attachments, removed from folder {folder_id}")
            await self.data_entities_processor.delete_record_by_external_id(self.connector_id, message_id)

    def _received_window_ms(self) -> tuple[int | None, int | None]:
        """The Received Date filter as (start, end) epoch ms, each None when open."""
        flt = self.sync_filters.get(SyncFilterKey.RECEIVED_DATE)
        if flt is None or flt.is_empty():
            return None, None
        return flt.get_datetime_start(), flt.get_datetime_end()

    async def _delete_unseen_mail(self, folder_id: str, seen_ids: set[str]) -> None:
        """Delete the folder's stored mails (their attachments go with them) whose id is not in
        ``seen_ids``.

        The read was complete (``read_delta_pages`` goes past Graph's cap on a filtered read) and every
        page of it was handed on, mails that failed to save included, so a stored mail it lacks is gone
        from the folder or was saved under another id type. Only mail surely inside the Received Date
        window counts: the read could not see mail outside it. The record keeps its creation time, at or
        before its receipt, so the window's end is moved a day earlier.
        shortcut: assumes a mail is received within a day of its creation; store receivedDateTime
        on the record if mail drafted long before sending must be told apart at the window's end.
        """
        start, end = self._received_window_ms()
        if end is not None:
            end -= _DAY_MS
        after_key: str | None = None
        while True:
            page = await self.data_entities_processor.get_records_in_record_group(
                self.connector_id, folder_id, _RECORD_SCAN_PAGE_SIZE, after_key,
            )
            for record in page:
                created = record.source_created_at
                in_window = created is not None and (start is None or created >= start) and (end is None or created < end)
                if (record.parent_external_record_id is None and record.external_record_id not in seen_ids
                        and (in_window or (start is None and end is None))):
                    self.logger.debug(f"Deleting mail {record.external_record_id}: no longer in folder {folder_id}")
                    await self.data_entities_processor.delete_record_by_external_id(
                        self.connector_id, record.external_record_id
                    )
            if len(page) < _RECORD_SCAN_PAGE_SIZE:
                break
            after_key = page[-1].id
