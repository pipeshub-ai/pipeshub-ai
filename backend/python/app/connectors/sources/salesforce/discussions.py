"""What people said about deals and cases, read for many records with a few queries.

Chatter answers for one record a request and allows a person a few hundred requests an hour, so with it the first import of an
ordinary org stands still for days. SOQL has no such limit. But only somebody with View All Data may list posts with it,
and a few posts say less there. For those ``Discussion.posts`` is None, and the caller asks Chatter for that record.

Posts and case comments come in the form of Chatter's own feed elements, so that one builder serves both ways.
"""

from __future__ import annotations

import asyncio
import html
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import islice
from typing import TYPE_CHECKING, Any

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.sources.salesforce.api_errors import salesforce_error
from app.connectors.sources.salesforce.field_security import refused_for_good
from app.connectors.sources.salesforce.soql_fields import (
    id_batches,
    query_bytes,
    readable_select,
    with_fields,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterable

# What the ids of each kind begin with.
DEAL_ID, CASE_ID, TASK_ID, _VERSION_ID = "006", "500", "00T", "068"

# Only what the connected user can select is asked for: an org without partner or customer sites has no Visibility.
_SELECT = {
    "FeedItem": (
        "SELECT Id, ParentId, Type, Title, Body, IsRichText, LinkUrl, RelatedRecordId, Visibility, Status, CreatedDate, "
        "CreatedBy.Name FROM FeedItem"
    ),
    "FeedComment": (
        "SELECT Id, FeedItemId, CommentBody, IsRichText, RelatedRecordId, Status, CreatedDate, CreatedBy.Name FROM FeedComment"
    ),
    "Task": "SELECT Id, WhatId, Subject, Description FROM Task",
}
_OPTIONAL = frozenset({
    "title", "isrichtext", "linkurl", "relatedrecordid", "visibility", "status", "createdby.name", "subject", "description",
})
# The rows that hang on a post, by the name its describe gives them.
_CHANGES = ("FeedTrackedChanges", "FieldName, OldValue, NewValue")
_ATTACHMENTS = ("FeedAttachments", "RecordId")
_CASE_COMMENTS = "SELECT Id, ParentId, IsPublished, CommentBody, CreatedDate, CreatedBy.Name FROM CaseComment"

EVERYONE, INTERNAL = "AllUsers", "InternalUsers"      # Visibility; internal: not for partners and customers
_PUBLISHED = ("Published", None)      # a post that waits for approval is for its author and the moderators

_RECORDS_AT_ONCE = 150
_IDS_IN_A_QUERY = 400
_ROWS_AT_ONCE = 5_000
# A discussion read ahead is used for the text the sync asked for, not for one somebody asks for much later.
_KEPT_FOR_S = 15 * 60
_KEPT = 4 * _RECORDS_AT_ONCE
_DUE_AT_MOST = 200_000
# The sign-in, a permission or the allowance is the cause: no smaller question fares better.
_REFUSES_ANY = frozenset({
    HttpStatusCode.UNAUTHORIZED.value, HttpStatusCode.FORBIDDEN.value, HttpStatusCode.CONFLICT.value,
    HttpStatusCode.TOO_MANY_REQUESTS.value,
})

_PICTURE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_ATTRIBUTE = re.compile(r"""\b(src|alt)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
_STORED_PICTURE = re.compile(r"sfdc://(\w{15})")

Row = dict[str, Any]


@dataclass
class Discussion:
    posts: list[Row] | None = None
    comments: list[Row] = field(default_factory=list)      # of a case
    has_chatter: bool = True      # False: Salesforce has no posts for the connected user, about no record


class NoChatterError(Exception):
    """Salesforce has no posts for the connected user: Chatter is off for them or for the whole org."""


class _TooManyRowsError(Exception):
    """More than fits in memory for several records at once."""


class ReadAhead:
    """Reads the discussion of a record together with those of the records the sync wrote after it: the indexer asks for the
    texts in about that order. One process does both; in another each record is read by itself."""

    def __init__(self, read: Callable[[list[str]], Awaitable[dict[str, Discussion]]]) -> None:
        """``read``: the discussions of the first of some records, and of as many of the others as come with it."""
        self._read = read
        self._due: dict[str, int] = {}      # the records whose text will be asked for, in the order they were written
        self._written = 0
        self._ahead: dict[str, tuple[float, Discussion]] = {}
        self._one_at_a_time = asyncio.Lock()

    def due(self, record_ids: Iterable[str]) -> None:
        """Before the sync writes these records: their texts will be asked for, and what was read of them is out of date."""
        for record_id in record_ids:
            self._ahead.pop(record_id, None)
            self._due.pop(record_id, None)
            if record_id.startswith((DEAL_ID, CASE_ID)) and len(self._due) < _DUE_AT_MOST:
                self._written += 1
                self._due[record_id] = self._written

    async def of(self, record_id: str) -> Discussion:
        if record_id in self._due:
            async with self._one_at_a_time:
                if record_id in self._due:
                    return await self._with_those_after(record_id)
        return (await self._read([record_id]))[record_id]

    async def _with_those_after(self, record_id: str) -> Discussion:
        now, written = time.monotonic(), self._due[record_id]
        self._ahead = {key: kept for key, kept in self._ahead.items() if now - kept[0] < _KEPT_FOR_S}
        if record_id in self._ahead:
            discussion = self._ahead.pop(record_id)[1]
        else:
            # Not from the first on: a record nobody indexes, as where people choose by hand, stays due.
            after = ((other, at) for other, at in self._due.items() if at > written and other not in self._ahead)
            others = dict(islice(after, _RECORDS_AT_ONCE - 1))
            try:
                found = await self._read([record_id, *others])
            except Exception as e:
                if not others or getattr(e, "status_code", None) in _REFUSES_ANY:
                    raise
                found = await self._read([record_id])
                # So one of the others is why, and would be each time. Each is read by itself now, and holds up none.
                for other, at in others.items():
                    if self._due.get(other) == at:
                        del self._due[other]
                others = {}
            discussion = found[record_id]
            for other, at in others.items():
                if other in found and self._due.get(other) == at:      # not written again meanwhile
                    self._ahead[other] = (now, found[other])
            for oldest in list(islice(self._ahead, max(0, len(self._ahead) - _KEPT))):
                del self._ahead[oldest]
        if self._due.get(record_id) == written:
            del self._due[record_id]
        return discussion


class DiscussionReader:
    def __init__(
        self, pages: Callable[[str, bool], AsyncIterator[list[Row]]],
        describe: Callable[[str], Awaitable[dict[str, Any] | None]], api_version: str,
    ) -> None:
        """``pages``: of a query, archived and deleted rows among them if the second argument says so. ``describe``: of an
        object, None when it cannot be read now, empty when the connected user has no such object."""
        self._pages = pages
        self._describe = describe
        self._versions = f"/services/data/v{api_version}/sobjects/ContentVersion"

    async def read(self, record_ids: list[str], *, posts: bool = True) -> dict[str, Discussion]:
        """The discussions of the first record, and of as many of the others as come in one go. ``posts``: False when the
        connected user may not list them. Raises what Salesforce answers when it refuses that, or fails, and
        ``NoChatterError`` when there are none to list."""
        while True:
            at_most = _ROWS_AT_ONCE if len(record_ids) > 1 else None
            try:
                listed = await self._posts(record_ids, at_most) if posts else None
                comments = await self._case_comments([i for i in record_ids if i.startswith(CASE_ID)], at_most)
            except _TooManyRowsError:
                record_ids = record_ids[:max(1, len(record_ids) // 4)]
                continue
            return {i: Discussion(listed[i] if listed else None, comments.get(i, [])) for i in record_ids}

    async def _posts(self, record_ids: list[str], at_most: int | None) -> dict[str, list[Row] | None] | None:
        """By record; None where only Chatter can tell, for all of them while posts cannot be described."""
        described = await self._describe("FeedItem")
        if described is None:
            return None
        if not described:
            if await self._has_posts():
                return None
            raise NoChatterError
        children = {child.get("relationshipName") for child in described.get("childRelationships") or ()}
        select = with_fields(await self._select("FeedItem"), [
            f"(SELECT {fields} FROM {name})" for name, fields in (_CHANGES, _ATTACHMENTS) if name in children])

        # A logged call is a task, and its post is the task's. Chatter shows it with the record the call was about.
        calls = {
            call["Id"]: call async for call in self._rows(
                await self._select("Task"), "WhatId", record_ids, at_most,
                more=" AND TaskSubtype = 'Call' AND IsDeleted = false", every=True)
        }
        try:
            posts = [
                post async for post in self._rows(select, "ParentId", [*record_ids, *calls], at_most)
                if post.get("Status") in _PUBLISHED and (post["ParentId"] not in calls or post["Type"] == "CallLogPost")
            ]
        except Exception as e:
            if _is_no_such_object(e) and not await self._has_posts():
                raise NoChatterError from e
            raise
        replies: dict[str, list[Row]] = defaultdict(list)
        if posts:
            parents = sorted({post["ParentId"] for post in posts})
            async for reply in self._rows(await self._select("FeedComment"), "ParentId", parents, at_most):
                if reply.get("Status") in _PUBLISHED:
                    replies[reply["FeedItemId"]].append(reply)
        files = await self._files([*posts, *(reply for post in posts for reply in replies[post["Id"]])])

        found: dict[str, list[Row] | None] = {record_id: [] for record_id in record_ids}
        for post in posts:
            call = calls.get(post["ParentId"])
            record_id = call["WhatId"] if call else post["ParentId"]
            unsaid = (post["Type"] == "CallLogPost" and not call) or (
                post["Type"] == "TrackedChange" and _CHANGES[0] not in children)
            if unsaid:
                found[record_id] = None
            elif found.get(record_id) is not None:
                found[record_id].append(self._element(post, call, replies[post["Id"]], files))
        return found

    async def _has_posts(self) -> bool:
        """Whether Salesforce has posts for the connected user. It can refuse a longer query for another reason."""
        try:
            _ = [page async for page in self._pages("SELECT Id FROM FeedItem LIMIT 1", False)]
        except Exception as e:
            if not refused_for_good(e):
                raise
            return not _is_no_such_object(e)
        return True

    async def _case_comments(self, case_ids: list[str], at_most: int | None) -> dict[str, list[Row]]:
        found: dict[str, list[Row]] = defaultdict(list)
        try:
            async for comment in self._rows(_CASE_COMMENTS, "ParentId", case_ids, at_most):
                found[comment["ParentId"]].append({
                    "id": comment["Id"], "type": "CaseComment", "createdDate": _date(comment), "actor": _author(comment),
                    "visibility": EVERYONE if comment.get("IsPublished") else INTERNAL,
                    "body": _body(comment.get("CommentBody"), rich=False),
                })
        except Exception as e:
            if not _is_no_such_object(e):
                raise
        return found

    async def _select(self, sobject: str) -> str:
        described = await self._describe(sobject)
        return readable_select(_SELECT[sobject], described or {}, _OPTIONAL)[0]

    async def _rows(
        self, select: str, by: str, ids: list[str], at_most: int | None, *, more: str = "", every: bool = False,
    ) -> AsyncIterator[Row]:
        """The rows whose field ``by`` holds one of ``ids``."""
        read = 0
        for batch in id_batches(query_bytes(f"{select} WHERE {by} IN (){more}"), ids, _IDS_IN_A_QUERY):
            in_list = "','".join(batch)
            async for page in self._pages(f"{select} WHERE {by} IN ('{in_list}'){more}", every):
                read += len(page)
                if at_most is not None and read > at_most:
                    raise _TooManyRowsError
                for row in page:
                    yield row

    async def _files(self, said: list[Row]) -> dict[str, str]:
        """By the version a post names, its document, and by the document of a picture in a text, its newest version."""
        versions = {name for row in said for name in _attached(row) if name.startswith(_VERSION_ID)}
        pictures = {name for row in said for name in _STORED_PICTURE.findall(row.get("Body") or row.get("CommentBody") or "")}
        select = "SELECT Id, ContentDocumentId FROM ContentVersion"
        found = {row["Id"]: row["ContentDocumentId"] async for row in self._rows(select, "Id", sorted(versions), None)}
        async for row in self._rows(select, "ContentDocumentId", sorted(pictures), None, more=" AND IsLatest = true"):
            found[row["ContentDocumentId"][:15]] = row["Id"]
        return found

    def _element(self, post: Row, call: Row | None, replies: list[Row], files: dict[str, str]) -> Row:
        """A post as Chatter's feed gives it, with every reply. A tracked change says nothing but its changes: those the
        reader of the text may not see are taken out by field."""
        if post["Type"] == "TrackedChange":
            post = {**post, "Title": None, "LinkUrl": None, "Body": None}
        title, link = (html.escape(post.get(name) or "") for name in ("Title", "LinkUrl"))
        head = f'<p><a href="{link}">{title or link}</a></p>' if link else f"<p><strong>{title}</strong></p>" if title else ""
        capabilities: Row = {
            "trackedChanges": {"changes": [
                {"fieldName": (change.get("FieldName") or "").rpartition(".")[2],
                 "oldValue": change.get("OldValue"), "newValue": change.get("NewValue")}
                for change in _children(post, _CHANGES[0])
            ]},
            "files": {"items": _documents(post, files)},
            "comments": {"page": {"items": [
                {"id": reply["Id"], "createdDate": _date(reply), "user": _author(reply),
                 "body": self._body_with_pictures(reply.get("CommentBody"), reply, files),
                 "capabilities": {"files": {"items": _documents(reply, files)}}}
                for reply in sorted(replies, key=lambda reply: (reply.get("CreatedDate") or "", reply["Id"]))
            ]}},
        }
        if call is not None:
            capabilities["enhancedLink"] = {
                "title": call.get("Subject"), "description": html.escape(call.get("Description") or "", quote=False)}
        return {
            "id": post["Id"], "type": post["Type"], "createdDate": _date(post), "actor": _author(post),
            "visibility": post.get("Visibility"), "capabilities": capabilities,
            "body": self._body_with_pictures(post.get("Body"), post, files, head),
        }

    def _body_with_pictures(self, text: str | None, row: Row, files: dict[str, str], head: str = "") -> Row:
        """A text whose stored pictures are segments of their own: the builder fetches those."""
        body = _body(text, rich=bool(row.get("IsRichText")), head=head)
        segments: list[Row] = []
        rest = 0
        for picture in _PICTURE.finditer(body["text"]):
            named = {name.lower(): double or single for name, double, single in _ATTRIBUTE.findall(picture.group())}
            stored = _STORED_PICTURE.match(named.get("src", ""))
            if stored is None:
                continue
            segments.append({"type": "Text", "text": body["text"][rest:picture.start()]})
            rest = picture.end()
            version, alt = files.get(stored.group(1)), named.get("alt", "")
            segments.append(
                {"type": "InlineImage", "altText": alt, "url": f"{self._versions}/{version}/VersionData"} if version
                else {"type": "Text", "text": alt})
        return {**body, "messageSegments": [*segments, {"type": "Text", "text": body["text"][rest:]}]}


def _is_no_such_object(error: Exception) -> bool:
    """Whether the object a query names is not there, for the org or for the connected user."""
    answer = salesforce_error(error)
    return answer is not None and answer.error_code == "INVALID_TYPE"


def _body(text: str | None, *, rich: bool, head: str = "") -> Row:
    """As HTML: a plain text is escaped, or what it says between < and > would be lost."""
    text = text or ""
    if not rich:
        text = html.escape(text, quote=False).replace("\r\n", "\n").replace("\n", "<br>")
    text = head + text
    return {"text": text, "isRichText": True, "messageSegments": [{"type": "Text", "text": text}]}


def _date(row: Row) -> str | None:
    """As Chatter writes it."""
    return row["CreatedDate"].replace("+0000", "Z") if row.get("CreatedDate") else None


def _author(row: Row) -> Row:
    return {"name": (row.get("CreatedBy") or {}).get("Name")}


def _children(row: Row, name: str) -> list[Row]:
    return (row.get(name) or {}).get("records") or []


def _attached(row: Row) -> list[str]:
    """What a post or reply names as its files: versions or documents."""
    named = [row.get("RelatedRecordId"), *(child.get("RecordId") for child in _children(row, _ATTACHMENTS[0]))]
    return [name for name in named if name]


def _documents(row: Row, files: dict[str, str]) -> list[Row]:
    found = (files.get(name) if name.startswith(_VERSION_ID) else name for name in _attached(row))
    return [{"id": document} for document in dict.fromkeys(found) if document]
