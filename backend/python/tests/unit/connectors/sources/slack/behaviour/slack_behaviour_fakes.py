"""Fakes for behaviour tests of the Slack connectors.

Only two things are faked. Slack itself is an in-memory workspace answering the
real ``slack_sdk.WebClient`` at the point where it opens a URL, so request
encoding, the SDK's error handling and our ``SlackDataSource`` wrapper all run
for real; file downloads go through ``httpx.MockTransport``. Our databases
(records, record groups, users, roles and sync checkpoints) are kept in memory
with the same "a save replaces what was stored" rule the real processor uses,
so a second sync sees what the first one wrote.
"""

from __future__ import annotations

import copy
import io
import json
import time
import urllib.error
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from http.client import HTTPMessage
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import parse_qs, urlparse

import httpx

from app.connectors.core.base.connector.source_user_listing import Presence
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    AuthenticatorLink,
    AuthenticatorLinkResult,
)
from app.models.entities import MessageRecord, Record, RecordGroup
from app.models.permission import EntityType
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    is_live_record,
    matches_visibility,
)
from tests.support.config_double import bridge_cas_class

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from urllib.request import Request

TEAM_ID = "T0ACME"
DOMAIN = "acme"
BOT_TOKEN = "xoxb-bot-token-1"
USER_TOKEN = "xoxp-user-token-1"


def ts_minutes_ago(minutes: float) -> str:
    """A Slack message timestamp ``minutes`` before now, in Slack's 6-decimal form."""
    return f"{time.time() - minutes * 60:.6f}"


@dataclass
class SlackCall:
    method: str
    params: dict[str, str]
    token: Optional[str]


@dataclass
class SlackError:
    """A Slack failure reported the usual way: HTTP 200 with ``ok: false``."""
    code: str


@dataclass
class RateLimited:
    """Slack's rate limiting: a real HTTP 429 carrying ``Retry-After``."""
    retry_after: int = 30


@dataclass
class HttpFailure:
    status: int = 500


@dataclass
class _Fault:
    method: str
    reply: object
    times: Optional[int]
    when: Optional[Callable[[dict[str, str]], bool]]


@dataclass
class SlackWorkspace:
    """A Slack workspace answering the Web API methods the connectors call.

    Channels, members, users and messages live in plain dicts that tests edit
    between syncs. ``page_size`` caps how many items one page returns for a
    method, which is how pagination is staged. ``fail`` injects failures for
    matching calls; every call is recorded in ``calls``.
    """

    users: list[dict[str, Any]] = field(default_factory=list)
    channels: dict[str, dict[str, Any]] = field(default_factory=dict)
    members: dict[str, list[str]] = field(default_factory=dict)
    history: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    replies: dict[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)
    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    downloads: dict[str, object] = field(default_factory=dict)
    usergroups: list[dict[str, Any]] = field(default_factory=list)
    page_size: dict[str, int] = field(default_factory=dict)
    valid_tokens: set[str] = field(default_factory=lambda: {BOT_TOKEN, USER_TOKEN})
    # Rotating tokens past their 12 hours, which Slack refuses with token_expired.
    expired_tokens: set[str] = field(default_factory=set)
    auth_user_id: Optional[str] = None
    # When set, conversations.list refuses types whose read scope is not granted,
    # as Slack does, and every reply carries them in X-OAuth-Scopes (unless
    # scopes_header is off).
    granted_scopes: set[str] | None = None
    scopes_header: bool = True
    calls: list[SlackCall] = field(default_factory=list)
    downloads_seen: list[httpx.Request] = field(default_factory=list)
    hooks: list[tuple[str, Callable[[dict[str, str]], None]]] = field(default_factory=list)
    # Set as Slack sets it when a plan limit hides part of a channel's history.
    history_limited: bool = False
    _faults: list[_Fault] = field(default_factory=list)

    # ── building the workspace ────────────────────────────────────────────

    def add_user(
        self, uid: str, email: Optional[str], name: str, *,
        guest: bool = False, bot: bool = False, deleted: bool = False,
    ) -> dict[str, Any]:
        user = {
            "id": uid, "name": name.lower(), "deleted": deleted, "is_bot": bot,
            "is_restricted": guest, "is_ultra_restricted": False,
            "profile": {"real_name": name, "display_name": name, **({"email": email} if email else {})},
        }
        self.users.append(user)
        return user

    def add_channel(
        self, cid: str, name: str, *, kind: str = "public", members: Optional[list[str]] = None,
        archived: bool = False, is_member: bool = True, dm_with: Optional[str] = None,
    ) -> dict[str, Any]:
        channel: dict[str, Any] = {
            "id": cid, "name": name, "created": int(time.time()) - 86400 * 60,
            "is_channel": kind in ("public", "private"), "is_private": kind in ("private", "mpim"),
            "is_im": kind == "im", "is_mpim": kind == "mpim", "is_archived": archived,
            "is_member": is_member, "topic": {"value": f"{name} topic"},
        }
        if kind == "im":
            channel["user"] = dm_with
            channel.pop("name")
        self.channels[cid] = channel
        self.members[cid] = list(members or [])
        self.history.setdefault(cid, [])
        return channel

    def post(self, cid: str, ts: str, user: str, text: str, **extra: object) -> dict[str, Any]:
        msg = {"type": "message", "ts": ts, "user": user, "text": text, **extra}
        self.history[cid].append(msg)
        return msg

    def reply(self, cid: str, thread_ts: str, ts: str, user: str, text: str, **extra: object) -> dict[str, Any]:
        parent = next(m for m in self.history[cid] if m["ts"] == thread_ts)
        msg = {"type": "message", "ts": ts, "user": user, "text": text, "thread_ts": thread_ts, **extra}
        thread = self.replies.setdefault((cid, thread_ts), [])
        thread.append(msg)
        parent["thread_ts"] = thread_ts
        parent["reply_count"] = len(thread)
        parent["latest_reply"] = max(m["ts"] for m in thread)
        return msg

    def delete(self, cid: str, ts: str, *, thread_ts: Optional[str] = None) -> None:
        """Delete a message as Slack does: history and replies omit it, and a parent that
        still has replies is listed as a tombstone. A deleted reply lowers its parent's count."""
        if thread_ts:
            thread = self.replies[(cid, thread_ts)]
            thread[:] = [m for m in thread if m["ts"] != ts]
            parent = next(m for m in self.history[cid] if m["ts"] == thread_ts)
            parent["reply_count"] = len(thread)
            if thread:
                parent["latest_reply"] = max(m["ts"] for m in thread)
            else:
                for key in ("reply_count", "latest_reply"):
                    parent.pop(key, None)
            if not thread and parent.get("subtype") == "tombstone":
                self.history[cid].remove(parent)
            return
        msg = next(m for m in self.history[cid] if m["ts"] == ts)
        if self.replies.get((cid, ts)):
            msg.clear()
            msg.update({
                "type": "message", "subtype": "tombstone", "ts": ts, "thread_ts": ts, "user": "USLACKBOT",
                "text": "This message was deleted.", "hidden": True,
                "reply_count": len(self.replies[(cid, ts)]),
                "latest_reply": max(m["ts"] for m in self.replies[(cid, ts)]),
            })
            return
        self.history[cid].remove(msg)

    def add_file(
        self, fid: str, name: str, content: bytes = b"file-bytes", *,
        mimetype: str = "application/pdf", filetype: str = "pdf",
    ) -> dict[str, Any]:
        url = f"https://files.slack.com/files-pri/{TEAM_ID}-{fid}/download/{name}"
        fd = {
            "id": fid, "name": name, "mimetype": mimetype, "filetype": filetype,
            "size": len(content), "created": int(time.time()) - 3600,
            "url_private": url, "url_private_download": url,
            "permalink": f"https://{DOMAIN}.slack.com/files/U1/{fid}/{name}",
        }
        self.files[fid] = fd
        self.downloads[url] = content
        return fd

    # ── staging failures ──────────────────────────────────────────────────

    def fail(
        self, method: str, reply: object, *, times: Optional[int] = 1,
        when: Optional[Callable[[dict[str, str]], bool]] = None,
    ) -> None:
        """Answer the next ``times`` matching calls to ``method`` with ``reply`` (None = forever)."""
        self._faults.append(_Fault(method, reply, times, when))

    def on_call(self, method: str, hook: Callable[[dict[str, str]], None]) -> None:
        """Run ``hook(params)`` before answering each call to ``method``."""
        self.hooks.append((method, hook))

    def calls_to(self, method: str) -> list[SlackCall]:
        return [c for c in self.calls if c.method == method]

    # ── the transport ─────────────────────────────────────────────────────

    def urlopen(self, req: Request, *_: object, **__: object) -> "_FakeHTTPResponse":
        """Stands in for ``urllib.request.urlopen`` inside ``slack_sdk``."""
        parsed = urlparse(req.full_url)
        if parsed.hostname not in ("slack.com", "www.slack.com") or not parsed.path.startswith("/api/"):
            raise AssertionError(f"unexpected Slack URL {req.full_url}")
        method = parsed.path[len("/api/"):]
        params = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=True).items()}
        if req.data:
            params.update({k: v[0] for k, v in parse_qs(req.data.decode(), keep_blank_values=True).items()})
        auth = req.get_header("Authorization") or ""
        token = auth.removeprefix("Bearer ") or None
        self.calls.append(SlackCall(method, params, token))

        for hook_method, hook in list(self.hooks):
            if hook_method == method:
                hook(params)

        for fault in list(self._faults):
            if fault.method == method and (fault.when is None or fault.when(params)):
                if fault.times is not None:
                    fault.times -= 1
                    if fault.times <= 0:
                        self._faults.remove(fault)
                return self._render_failure(req.full_url, fault.reply)

        if token in self.expired_tokens:
            return _json(200, {"ok": False, "error": "token_expired"})
        if token not in self.valid_tokens:
            return _json(200, {"ok": False, "error": "invalid_auth"})
        handler = getattr(self, "_api_" + method.replace(".", "_"), None)
        if handler is None:
            return _json(200, {"ok": False, "error": "unknown_method"})
        headers = {}
        if self.granted_scopes is not None and self.scopes_header:
            headers["x-oauth-scopes"] = ",".join(sorted(self.granted_scopes))
        return _json(200, handler(params), headers)

    @staticmethod
    def _render_failure(url: str, reply: object) -> "_FakeHTTPResponse":
        if isinstance(reply, SlackError):
            return _json(200, {"ok": False, "error": reply.code})
        if isinstance(reply, RateLimited):
            raise _http_error(url, 429, {"ok": False, "error": "ratelimited"}, {"Retry-After": str(reply.retry_after)})
        if isinstance(reply, HttpFailure):
            raise _http_error(url, reply.status, {"ok": False, "error": "internal_error"}, {})
        raise AssertionError(f"unknown fault {reply!r}")

    def file_host(self, request: httpx.Request) -> httpx.Response:
        """Serves ``files.slack.com`` downloads to the connector's httpx client."""
        self.downloads_seen.append(request)
        body = self.downloads.get(str(request.url))
        if body is None:
            return httpx.Response(404, text="not found")
        if isinstance(body, httpx.Response):
            return body
        if request.headers.get("authorization", "").removeprefix("Bearer ") not in self.valid_tokens:
            return httpx.Response(200, headers={"content-type": "text/html"}, text="<html>sign in</html>")
        return httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=body)

    # ── pagination ────────────────────────────────────────────────────────

    def _page(self, method: str, items: list[Any], params: dict[str, str]) -> tuple[list[Any], str]:
        limit = min(int(params.get("limit") or 100), self.page_size.get(method, 10**6))
        cursor = params.get("cursor") or ""
        offset = int(cursor.removeprefix("page:")) if cursor else 0
        page = items[offset: offset + limit]
        more = offset + limit < len(items)
        return page, (f"page:{offset + limit}" if more else "")

    @staticmethod
    def _in_window(ts: str, params: dict[str, str]) -> bool:
        inclusive = params.get("inclusive") in ("1", "true")
        value = float(ts)
        if params.get("oldest"):
            oldest = float(params["oldest"])
            if value < oldest or (value == oldest and not inclusive):
                return False
        if params.get("latest"):
            latest = float(params["latest"])
            if value > latest or (value == latest and not inclusive):
                return False
        return True

    # ── Web API methods ───────────────────────────────────────────────────

    def _api_auth_test(self, params: dict[str, str]) -> dict[str, Any]:
        reply = {"ok": True, "url": f"https://{DOMAIN}.slack.com/", "team": "Acme", "team_id": TEAM_ID,
                 "user_id": self.auth_user_id or "UBOT"}
        # As Slack answers: a bot token also names its bot, a user token only the user
        if "xoxb-" in (self.calls[-1].token or ""):
            reply["bot_id"] = "B0APPBOT"
        return reply

    def _api_team_info(self, params: dict[str, str]) -> dict[str, Any]:
        return {"ok": True, "team": {"id": TEAM_ID, "name": "Acme", "domain": DOMAIN}}

    def _api_users_list(self, params: dict[str, str]) -> dict[str, Any]:
        page, nxt = self._page("users.list", self.users, params)
        return {"ok": True, "members": page, "response_metadata": {"next_cursor": nxt}}

    def _api_users_info(self, params: dict[str, str]) -> dict[str, Any]:
        user = next((u for u in self.users if u["id"] == params.get("user")), None)
        return {"ok": True, "user": user} if user else {"ok": False, "error": "user_not_found"}

    def _api_usergroups_list(self, params: dict[str, str]) -> dict[str, Any]:
        return {"ok": True, "usergroups": self.usergroups}

    def _api_usergroups_users_list(self, params: dict[str, str]) -> dict[str, Any]:
        group = next((g for g in self.usergroups if g["id"] == params.get("usergroup")), None)
        return {"ok": True, "users": (group or {}).get("users", [])}

    @staticmethod
    def _channel_type(channel: dict[str, Any]) -> str:
        if channel["is_im"]:
            return "im"
        if channel["is_mpim"]:
            return "mpim"
        return "private_channel" if channel["is_private"] else "public_channel"

    _TYPE_READ_SCOPE = {
        "public_channel": "channels:read", "private_channel": "groups:read",
        "im": "im:read", "mpim": "mpim:read",
    }

    def _api_conversations_list(self, params: dict[str, str]) -> dict[str, Any]:
        types = set((params.get("types") or "public_channel").split(","))
        if self.granted_scopes is not None:
            needed = sorted(self._TYPE_READ_SCOPE[t] for t in types if self._TYPE_READ_SCOPE[t] not in self.granted_scopes)
            if needed:
                return {"ok": False, "error": "missing_scope", "needed": needed[0],
                        "provided": ",".join(sorted(self.granted_scopes))}
        skip_archived = params.get("exclude_archived") in ("1", "true")
        listed = [
            c for c in self.channels.values()
            if self._channel_type(c) in types and not (skip_archived and c["is_archived"])
        ]
        page, nxt = self._page("conversations.list", listed, params)
        return {"ok": True, "channels": page, "response_metadata": {"next_cursor": nxt}}

    def _api_conversations_members(self, params: dict[str, str]) -> dict[str, Any]:
        cid = params.get("channel", "")
        if cid not in self.channels:
            return {"ok": False, "error": "channel_not_found"}
        page, nxt = self._page("conversations.members", self.members[cid], params)
        return {"ok": True, "members": page, "response_metadata": {"next_cursor": nxt}}

    def _api_conversations_join(self, params: dict[str, str]) -> dict[str, Any]:
        channel = self.channels.get(params.get("channel", ""))
        if not channel:
            return {"ok": False, "error": "channel_not_found"}
        if channel["is_private"]:
            return {"ok": False, "error": "method_not_supported_for_channel_type"}
        if channel["is_archived"]:
            return {"ok": False, "error": "is_archived"}
        channel["is_member"] = True
        return {"ok": True, "channel": channel}

    def _api_conversations_history(self, params: dict[str, str]) -> dict[str, Any]:
        cid = params.get("channel", "")
        channel = self.channels.get(cid)
        if not channel:
            return {"ok": False, "error": "channel_not_found"}
        # Slack: only a user token reads a public channel it is not in.
        user_reads_public = not channel["is_private"] and (self.calls[-1].token or "").startswith("xoxp-")
        if not channel["is_member"] and not user_reads_public:
            return {"ok": False, "error": "not_in_channel"}
        msgs = sorted(
            (m for m in self.history[cid] if self._in_window(m["ts"], params)),
            key=lambda m: float(m["ts"]), reverse=True,
        )
        page, nxt = self._page("conversations.history", msgs, params)
        reply = {"ok": True, "messages": page, "has_more": bool(nxt), "response_metadata": {"next_cursor": nxt}}
        if self.history_limited:
            reply["is_limited"] = True
        return reply

    def _api_conversations_replies(self, params: dict[str, str]) -> dict[str, Any]:
        cid, thread_ts = params.get("channel", ""), params.get("ts", "")
        parent = next((m for m in self.history.get(cid, []) if m["ts"] == thread_ts), None)
        if parent is None:
            return {"ok": False, "error": "thread_not_found"}
        thread = sorted(
            (m for m in self.replies.get((cid, thread_ts), []) if self._in_window(m["ts"], params)),
            key=lambda m: float(m["ts"]),
        )
        page, nxt = self._page("conversations.replies", [parent, *thread], params)
        return {"ok": True, "messages": page, "has_more": bool(nxt), "response_metadata": {"next_cursor": nxt}}

    def _api_files_info(self, params: dict[str, str]) -> dict[str, Any]:
        fd = self.files.get(params.get("file", ""))
        return {"ok": True, "file": fd} if fd else {"ok": False, "error": "file_not_found"}


class _FakeHTTPResponse:
    def __init__(self, status: int, body: bytes, headers: HTTPMessage) -> None:
        self.code = self.status = status
        self.headers = headers
        self._body = body

    def read(self) -> bytes:
        return self._body


def _headers(extra: dict[str, str]) -> HTTPMessage:
    msg = HTTPMessage()
    msg["Content-Type"] = "application/json; charset=utf-8"
    for key, value in extra.items():
        msg[key] = value
    return msg


def _json(status: int, payload: dict[str, Any], headers: dict[str, str] | None = None) -> _FakeHTTPResponse:
    return _FakeHTTPResponse(status, json.dumps(payload).encode(), _headers(headers or {}))


def _http_error(url: str, status: int, payload: dict[str, Any], headers: dict[str, str]) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, status, "error", _headers(headers), io.BytesIO(json.dumps(payload).encode()))


class FakeSlackStore:
    """In-memory stand-in for ``DataSourceEntitiesProcessor``.

    Saving a record group or a role replaces its stored access list, exactly
    like the real processor (it deletes the old permission edges first), so a
    test can see access being wiped. Only the methods the Slack connectors call
    are implemented.
    """

    async def skips_permission_writes(self, connector_id: str | None) -> bool:
        return False  # licensed: the licence gate has its own tests

    def __init__(
        self, org_id: str = "org-1", creator_email: Optional[str] = None, authenticator_email: str | None = None,
    ) -> None:
        self.org_id = org_id
        self.creator_email = creator_email
        # Who authenticated the connector; None stands for a user the graph cannot name.
        self.authenticator_email = authenticator_email
        # (email, source user id) per link the connector asked for, and how often it unlinked.
        self.links: list[tuple[str | None, str | None]] = []
        self.stored_link: tuple[str | None, str | None] | None = None
        self.unlinks = 0
        # Lowercased emails holding the membership an external collaborator gets on the app.
        # A member's own comes from on_new_app_users.
        self.external_members: set[str] = set()
        # What the connector wrote, in order: (method, external ids of the groups it saved).
        self.events: list[tuple[str, tuple[str, ...]]] = []
        self.records: dict[str, Record] = {}
        self.record_groups: dict[str, Any] = {}
        self.group_access: dict[str, list[Any]] = {}
        self.app_users: dict[str, Any] = {}
        self.roles: dict[str, tuple[Any, list[Any]]] = {}
        self.user_groups: dict[str, tuple[Any, list[Any]]] = {}
        self.record_batches: list[list[Record]] = []
        self.content_updates: list[Record] = []
        self.reindexed: list[Record] = []
        # External ids of the records the connector deleted.
        self.deleted: list[str] = []
        # Records the processor leaves unwritten (a schema rejection, a record in the trash):
        # ``on_new_records`` neither stores them nor returns them among the saved ones.
        self.leaves_unwritten: Callable[[Record], bool] = lambda record: False
        # Whether a full sync of the connector is in progress, as the processor tracks it.
        self.full_sync_in_progress = False
        # The authenticators a listing showed, as the processor's listed-authenticators marker keeps them.
        self.listed_authenticators: set[str] = set()
        # Connector ids each sync asked to start the chat-author backfill for, in order.
        self.chat_author_backfills: list[str] = []
        self.app_messages_skipped: dict[str, bool] = {}
        self.app_messages_skipped_from_stored: dict[str, int] = {}

    def start_chat_author_backfill(self, connector_id: str) -> None:
        """Synchronous and detached, as the processor's: the sync goes on at once, so the fake only records it."""
        self.chat_author_backfills.append(connector_id)

    async def mark_app_messages_skipped(self, connector_id: str, *, skipped: bool) -> None:
        """Keeps the last word per connector, as the processor's mark on the connector node does; a clear drops the
        bound with it."""
        self.app_messages_skipped[connector_id] = skipped
        if not skipped:
            self.app_messages_skipped_from_stored.pop(connector_id, None)

    async def app_messages_skipped_from(self, connector_id: str) -> int | None:
        return self.app_messages_skipped_from_stored.get(connector_id)

    async def lower_app_messages_skipped_from(self, connector_id: str, from_ms: int) -> None:
        self.app_messages_skipped_from_stored[connector_id] = from_ms

    def note_kept_records(self, connector_id: str, record_ids: list[str], *, access_read: bool = False) -> None:
        """The unlink after a full sync is not faked, so there is nothing for a kept record to escape."""

    async def note_kept_record_group(self, connector_id: str, external_group_id: str) -> None:
        """As ``note_kept_records``: a test that checks what was kept sets its own."""

    async def get_app_user_links(self, connector_id: str) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(id=u.id, source_user_id=u.source_user_id, email=u.email)
            for u in self.app_users.values() if getattr(u, "source_user_id", None)
        ]

    async def withdraw_app_user_access(self, connector_id: str, users: list[Any], *, drop_grants: bool = False) -> bool:
        """Drops the users' link to the app, as the processor's; True as when the permission write gate lets it."""
        self.events.append(("withdraw_app_user_access", tuple(u.source_user_id for u in users)))
        gone = {u.id for u in users if u.id}
        self.app_users = {k: u for k, u in self.app_users.items() if u.id not in gone}
        return True

    async def on_new_app_users(self, users: list[Any]) -> None:
        for user in users:
            existing = self.app_users.get(user.source_user_id)
            if existing:
                user.id = existing.id
            self.app_users[user.source_user_id] = user

    async def get_all_app_users(self, connector_id: str) -> list[Any]:
        return list(self.app_users.values())

    async def get_app_creator_user(self, connector_id: str) -> Optional[SimpleNamespace]:
        return SimpleNamespace(email=self.creator_email) if self.creator_email else None

    async def get_app_authenticator_user(self, connector_id: str, created_by: str | None) -> dict[str, Any]:
        return {"email": self.authenticator_email} if self.authenticator_email else {}

    async def link_authenticator_to_source_user(
        self, connector_id: str, created_by: str, email: str, source_user_id: str, app_name: object,
        *, presence: Presence, listing: object = None,
    ) -> AuthenticatorLinkResult:
        """The real processor's rule: an authenticator the listing shows PRESENT is never linked and loses an
        existing link; only one proved ABSENT is linked."""
        if listing is not None:
            # As the processor: what the listing shows about the authenticator it resolves decides.
            presence = listing.presence(self.authenticator_email)
        creator = (self.authenticator_email or "").strip().lower()
        if creator and (presence is Presence.PRESENT or creator in self.listed_authenticators):
            # Recorded as listed, as the processor's marker: never linked again, whatever later listings show.
            self.listed_authenticators.add(creator)
            had, self.stored_link = self.stored_link, None
            return AuthenticatorLinkResult(AuthenticatorLink.UNLINKED if had else AuthenticatorLink.UNCHANGED)
        if not email or not source_user_id:
            return AuthenticatorLinkResult(AuthenticatorLink.UNCHANGED)
        if creator and email.strip().lower() == creator:
            # Their own account: nothing to link, and a link to another account goes.
            had, self.stored_link = self.stored_link, None
            return AuthenticatorLinkResult(AuthenticatorLink.UNLINKED if had else AuthenticatorLink.UNCHANGED)
        if presence is not Presence.ABSENT:
            return AuthenticatorLinkResult(AuthenticatorLink.UNCHANGED)
        self.links.append((email, source_user_id))
        self.stored_link = (email, source_user_id)
        return AuthenticatorLinkResult(AuthenticatorLink.UNCHANGED)

    async def authenticator_has_source_account(self, connector_id: str, created_by: str | None) -> bool:
        """TRANSITIONAL, as the processor's: a stored source user with the authenticator's email."""
        creator = (self.authenticator_email or "").strip().lower()
        return bool(creator) and creator in {
            (u.email or "").strip().lower() for u in self.app_users.values() if getattr(u, "source_user_id", None)
        }

    async def unlink_authenticator(self, connector_id: str) -> None:
        self.unlinks += 1
        self.stored_link = None

    async def on_external_app_users(self, emails: list[str], connector_id: str) -> None:
        """Create-only, as the processor's: a member keeps the edge the user sync gave them."""
        self.events.append(("on_external_app_users", ()))
        members = {(user.email or "").lower() for user in self.app_users.values()}
        self.external_members |= {email.lower() for email in emails if email.lower() not in members}

    async def reap_external_app_users(self, connector_id: str) -> int:
        """Drops an external membership once no channel grants its holder anything, as the
        processor's does. Returns the people it removed, of which the fake keeps none."""
        self.events.append(("reap_external_app_users", ()))
        granted = {
            (p.email or "").lower()
            for permissions in self.group_access.values() for p in permissions
            if p.entity_type == EntityType.USER
        }
        self.external_members &= granted
        return 0

    async def on_new_app_roles(self, roles: list[tuple[Any, list[Any]]]) -> None:
        for role, members in roles:
            self.roles[role.source_role_id] = (role, list(members))

    async def on_new_user_groups(self, groups: list[tuple[Any, list[Any]]]) -> None:
        for group, members in groups:
            self.user_groups[group.source_user_group_id] = (group, list(members))

    async def on_new_record_groups(self, groups: list[tuple[Any, list[Any]]]) -> None:
        self.events.append(("on_new_record_groups", tuple(group.external_group_id for group, _ in groups)))
        for group, permissions in groups:
            existing = self.record_groups.get(group.external_group_id)
            if existing:
                group.id = existing.id
            self.record_groups[group.external_group_id] = group
            if permissions is not None:  # None: the grants are unknown and the stored ones stay
                self.group_access[group.external_group_id] = list(permissions)

    async def get_record_group_by_external_id(self, connector_id: str, external_id: str) -> Optional[RecordGroup]:
        return self.record_groups.get(external_id)

    async def on_new_records(self, records_with_permissions: list[tuple[Record, list[Any]]]) -> list[Record]:
        self.record_batches.append([rec for rec, _ in records_with_permissions])
        saved: list[Record] = []
        for record, _ in records_with_permissions:
            if self.leaves_unwritten(record):
                continue
            existing = self.records.get(record.external_record_id)
            if existing:
                record.id = existing.id
            self.records[record.external_record_id] = record
            saved.append(record)
        return saved

    async def get_record_by_external_id(self, connector_id: str, external_record_id: str) -> Optional[Record]:
        """A base Record, as both graph stores rebuild it: no subclass fields."""
        stored = self.records.get(external_record_id)
        return None if stored is None else Record.model_validate(stored.model_dump(include=set(Record.model_fields)))

    async def get_record_by_weburl(self, weburl: str) -> Optional[Record]:
        return None

    async def get_slack_message_records_in_span(
        self, connector_id: str, external_group_id: str, start_ms: int, end_ms: int,
    ) -> list[Record]:
        """Base records, as the graph stores answer it, oldest first."""
        found = sorted(
            (
                r for r in self.records.values()
                if r.record_type.value == "MESSAGE" and r.external_record_group_id == external_group_id
                and is_live_record(r) and r.source_created_at is not None and r.source_updated_at is not None
                and start_ms <= r.source_created_at and r.source_updated_at <= end_ms
            ),
            key=lambda r: (r.source_created_at, r.id),
        )
        return [Record.model_validate(r.model_dump(include=set(Record.model_fields))) for r in found]

    async def get_records_by_parent(
        self, connector_id: str, parent_external_record_id: str, record_type: Optional[str] = None,
    ) -> list[Record]:
        return [
            r for r in self.records.values()
            if r.parent_external_record_id == parent_external_record_id
            and (record_type is None or r.record_type.value == record_type)
            and is_live_record(r)
        ]

    def full_sync_running(self, connector_id: str) -> bool:
        return self.full_sync_in_progress

    async def get_records_in_record_group(
        self, connector_id: str, external_group_id: str, limit: int, after_key: str | None = None,
        *, visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[Record]:
        group = self.record_groups.get(external_group_id)
        if group is None:
            return []
        return await self.get_records_by_status(
            connector_id, None, limit=limit, record_group_id=group.id, after_key=after_key, visibility=visibility,
        )

    async def get_records_by_status(
        self, connector_id: str, status_filters: list[str] | None, limit: int | None = None, offset: int = 0,
        record_group_id: str | None = None, is_placeholder: bool | None = None, after_key: str | None = None,
        exclude_statuses: list[str] | None = None, visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[Record]:
        """Ordered by id and paged by ``after_key``, as the graph stores answer it."""
        found = sorted(
            (
                r for r in self.records.values()
                if (record_group_id is None or r.record_group_id == record_group_id)
                and (status_filters is None or r.indexing_status in status_filters)
                and r.indexing_status not in (exclude_statuses or [])
                and (is_placeholder is None or r.is_placeholder == is_placeholder)
                and (after_key is None or r.id > after_key)
                and matches_visibility(r, visibility)
            ),
            key=lambda r: r.id,
        )[offset:]
        return found if limit is None else found[:limit]

    async def on_record_deleted(self, record_id: str) -> bool:
        self.deleted.extend(k for k, r in self.records.items() if r.id == record_id)
        self.records = {k: r for k, r in self.records.items() if r.id != record_id}
        return False

    async def on_record_content_update(self, record: Record) -> None:
        self.content_updates.append(record)
        self.records[record.external_record_id] = record

    async def on_updated_record_permissions(self, record: Record, permissions: list[Any]) -> None:
        raise AssertionError("Slack records inherit access from their channel")

    async def reindex_existing_records(self, records: list[Record]) -> None:
        self.reindexed.extend(records)

    # ── assertions helpers ────────────────────────────────────────────────

    def access_emails(self, channel_id: str) -> set[str]:
        return {p.email for p in self.group_access.get(channel_id, []) if p.email}

    def messages(self) -> list[MessageRecord]:
        return [r for r in self.records.values() if isinstance(r, MessageRecord)]

    def message_ts_count(self) -> dict[str, int]:
        """How many stored message records carry each Slack message (by its ts)."""
        counts: dict[str, int] = {}
        for record in self.messages():
            for block in record.block_containers.blocks:
                counts[block.source_id] = counts.get(block.source_id, 0) + 1
        return counts

    def written_ts(self) -> list[str]:
        """Every Slack message ts written by ``on_new_records``, one entry per write."""
        seen: list[str] = []
        for batch in self.record_batches:
            for record in batch:
                if isinstance(record, MessageRecord):
                    seen.extend(b.source_id for b in record.block_containers.blocks)
        return seen


class FakeCheckpoints:
    """In-memory sync-point collection behind ``DataStoreProvider.transaction()``."""

    def __init__(self) -> None:
        self.sync_points: dict[str, dict[str, Any]] = {}

    async def get_sync_point(self, key: str, raise_on_error: bool = False) -> Optional[dict[str, Any]]:
        return self.sync_points.get(key)

    async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
        self.sync_points[key] = dict(data)

    async def delete_sync_point(self, key: str) -> None:
        self.sync_points.pop(key, None)

    def value(self, key_suffix: str) -> Optional[dict[str, Any]]:
        for key, data in self.sync_points.items():
            if key.endswith(key_suffix):
                return data
        return None

    @asynccontextmanager
    async def transaction(self, explicit: bool | None = None) -> AsyncIterator["FakeCheckpoints"]:
        yield self


class FakeConfigService:
    """Serves one connector's etcd config document, plus any other keys a test adds.

    Reads hand out copies, as etcd does, so a change only lands through ``set_config``.
    """

    def __init__(
        self, connector_id: str, config: dict[str, Any], others: dict[str, Any] | None = None,
    ) -> None:
        self.connector_id = connector_id
        self.config = config
        self.others = dict(others or {})
        self.writes: list[dict[str, Any]] = []

    @property
    def path(self) -> str:
        return f"/services/connectors/{self.connector_id}/config"

    async def get_config(self, path: str, default: object = None, **_: object) -> object:
        if path == self.path:
            return copy.deepcopy(self.config)
        return copy.deepcopy(self.others.get(path, default))

    async def set_config(self, path: str, value: Any, **_: object) -> bool:  # noqa: ANN401 - any etcd value
        if path == self.path:
            self.config = copy.deepcopy(value)
            self.writes.append(copy.deepcopy(value))
        else:
            self.others[path] = copy.deepcopy(value)
        return True

    async def delete_config(self, path: str) -> bool:
        """False for a key that was not set, as the store answers."""
        return self.others.pop(path, None) is not None

    async def create_config_if_absent(self, path: str, value: Any, **_: object) -> bool:  # noqa: ANN401
        if path == self.path or path in self.others:
            return False
        self.others[path] = copy.deepcopy(value)
        return True

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return [k for k in (self.path, *self.others) if k.startswith(directory)]


bridge_cas_class(FakeConfigService)
