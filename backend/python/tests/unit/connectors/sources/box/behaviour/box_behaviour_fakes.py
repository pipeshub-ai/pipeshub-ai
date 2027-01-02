"""Fakes for behaviour tests of the Box connector.

Only two things are faked: Box's HTTP API and our own databases. The connector,
``BoxDataSource`` and the Box SDK (``box_sdk_gen``) all run for real, including
the SDK's retry strategy, its client-credentials token fetch and its refresh on
401. The SDK's ``requests`` session is handed a transport adapter that answers
from a small in-memory Box enterprise, so no request can reach the network.
``token_age`` moves the Box client's clock, so a test can hold a token as old as it needs.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import pytest
import requests
from requests.adapters import BaseAdapter
from requests.structures import CaseInsensitiveDict

from app.connectors.core.base.connector.failure_notices import (
    ReconnectRequiredError,
    SyncIncompleteError,
)
from app.connectors.core.sync.full_sync_coverage import FullSyncSeen
from app.connectors.core.sync.run_context import (
    SyncRunStats,
    bind_run_stats,
    reset_run_stats,
)
from app.services.graph_db.common.record_visibility import is_live_record
from app.sources.client.box import box as box_client
from tests.support.config_double import bridge_cas_class
from tests.support.neo4j_values import storable

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator

    from app.connectors.sources.box.connector import BoxConnector
    from app.models.entities import AppUser, FileRecord, Record

ROOT_ID = "0"
SERVICE_ACCOUNT_ID = "svc-1"
# Box's answer to As-User for an account that cannot sign in, as a live enterprise gave it.
DEACTIVATED = "Unauthorized - User has been deactivated"
# Box refuses a users offset above this ("Queries with offset parameter value exceeding 10000 will be rejected").
MAX_USERS_OFFSET = 10000
# "The maximum offset for offset-based pagination is 9999" (https://developer.box.com/guides/api-calls/pagination/offset-based/).
MAX_ITEMS_OFFSET = 9999
# When the first staged event happened; each later one is a second after the one before, so a batch sorted by time is in
# the order the events were staged, however many there are.
EVENTS_START = datetime(2024, 3, 1, tzinfo=timezone.utc)


def token_age(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """The Box client's clock runs ``seconds`` ahead: the token it holds was issued that long ago."""
    real = time.monotonic
    monkeypatch.setattr(box_client, "time", SimpleNamespace(monotonic=lambda: real() + seconds))


@dataclass
class SeenRequest:
    method: str
    path: str
    query: dict[str, str]
    as_user: str | None
    token: str | None
    at: float = field(default_factory=time.monotonic)
    timeout: Any = None


@dataclass
class Fault:
    method: str
    path: str
    status: int
    remaining: int
    headers: dict[str, str]
    as_user: str | None = None
    query: dict[str, str] | None = None
    code: str = "staged failure"


class FakeBoxApi(BaseAdapter):
    """A tiny Box enterprise behind the Box REST paths the connector uses.

    Content is owned by users and is visible only to its owner or to a
    collaborator on it or on a folder above it, which is how Box answers an
    ``As-User`` request. An inactive owner's content is hidden from its
    collaborators unless the owner is kept available, and As-User for an
    inactive account answers 401 "User has been deactivated" (both seen on a
    live enterprise). Listing endpoints page the way Box does (offset/limit
    with Box's default page of 100, or a marker for file collaborations and for
    users with ``usemarker``), and ``fail`` queues error responses for the next
    matching requests. Like Box, the enterprise stream logs a DOWNLOAD for every
    content fetch, whoever asked for it.
    """

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self.users: dict[str, dict[str, Any]] = {}
        self.groups: dict[str, dict[str, Any]] = {}
        self.memberships: dict[str, list[str]] = {}
        self.items: dict[str, dict[str, Any]] = {}
        self.collaborations: dict[str, list[dict[str, Any]]] = {}
        self.events: list[dict[str, Any]] = []
        self.faults: list[Fault] = []
        self.requests: list[SeenRequest] = []
        self.token_forms: list[dict[str, str]] = []
        self.valid_tokens: set[str] = set()
        self._collab_seq = 0
        # Box's page sizes; tests shrink them to reach later pages with a handful of items.
        self.default_page = 100
        self.max_page = 1000
        self.page_cap: dict[str, int] = {}
        self._holds: list[tuple[str, str, dict[str, str], threading.Event, threading.Event]] = []
        self._cap = self.max_page
        # The pool settings of each client session the fake was mounted on (see conftest's box_api).
        self.pool_settings: list[dict[str, int]] = []
        # Users Box has deactivated: As-User for them is answered 401 (live answer recorded 2026-11-27).
        self.deactivated: set[str] = set()
        # Tokens Box issues but never accepts: the app's sign-in is refused.
        self.refuse_tokens = False
        self._throttle_until = 0.0
        self._throttle_retry_after = "1"
        self._gate: threading.Barrier | None = None
        self._gate_left = 0
        self._expire_on: list[tuple[str, str]] = []
        self._drops: dict[str, int] = {}
        # Seconds each token Box issues lasts.
        self.token_lifetime = 3600
        # Times a client session closed this adapter (a connector's cleanup closes its session).
        self.closed = 0
        self._first_fail: tuple[str, Exception, threading.Barrier | None, set[str]] | None = None
        self._refuse_from: tuple[str, str, str | None, Any] | None = None
        # Index in ``requests`` of the request from which Box refused the app (refuse_app_from).
        self.refused_at: int | None = None
        # The user the app signs in as. Authorizing the app again can give it a new one.
        self.service_account = SERVICE_ACCOUNT_ID
        # Whether items carry ``has_collaborations``, as a live Box answers when asked. Off unless a test turns it on:
        # with it, an item Box shows unshared is written with no collaborator read, which older tests did not model.
        self.reports_has_collaborations = False
        # Accounts Box refuses As-User for with a 401 whatever their status says.
        self.refuse_as_user: set[str] = set()
        # The status GET /users shows for an account, when it differs from the account's own: a list read before a change.
        self.listed_as: dict[str, str] = {}
        # Reads of files, folders and their collaborators Box refuses (``refuse_content``), by who asks (None: anyone):
        # status, code, and how many such reads still get through first.
        self._content_refused: dict[str | None, list[Any]] = {}
        # Users outside the enterprise (collaborators from elsewhere): not in a ``user_type=managed`` listing.
        self.external_users: set[str] = set()
        # Shared links: url -> (item id, who may open it: "open" for anyone, "collaborators" for those who see it).
        self.shared_links: dict[str, tuple[str, str]] = {}
        # Whether a group's collaboration counts for its members (their root, what they can see, their paths), as in Box.
        # Off unless a test turns it on: older tests read group shares through the group grant alone.
        self.resolves_groups = False
        # Groups the group list leaves out though they exist: Box still answers for their members.
        self.unlisted_groups: set[str] = set()
        # Items Box shows without naming who owns them.
        self.unnamed_owners: set[str] = set()
        # (path, As-User, callback): run once when the first such request arrives, before Box answers it (``flip``).
        self._flips: list[tuple[str, str | None, Any]] = []
        # Items in the trash, by id (``trash``). Box answers a read of any of them with its documented 404, and its trash
        # read (``GET /files/{id}/trash``) finds only the item moved to the trash itself, not what lies under it.
        self.trash_bin: dict[str, dict[str, Any]] = {}
        self.trashed_roots: set[str] = set()
        # False: the enterprise stream answers every type whatever `event_type` asks for.
        self.filters_event_types = True
        # Requests being answered right now, and the most at once.
        self.in_flight = 0
        self.peak_in_flight = 0
        # Stream positions Box no longer holds (older than its retention): a read from one is refused.
        self.rejected_positions: set[str] = set()
        # Whether the app may search the whole enterprise (``scope=enterprise_content``); Box answers 403 otherwise.
        self.enterprise_search = True
        # True: an enterprise search counts the matches but lists none of them (what Box answers an app whose service
        # account cannot read them).
        self.enterprise_search_hidden = False
        # True: an enterprise search answers no match at all (what Box often answers an app that is not an admin).
        self.enterprise_search_empty = False

    # ---- building the enterprise -------------------------------------------------

    def add_user(
        self, user_id: str, login: str, name: str = "", status: str = "active", keep_available: bool = False,
    ) -> dict[str, Any]:
        user = {"type": "user", "id": user_id, "login": login, "name": name or login.split("@")[0], "status": status,
                "is_collaborated_content_available_when_owner_inactive": keep_available}
        self.users[user_id] = user
        return user

    def set_status(self, user_id: str, status: str, keep_available: bool = False) -> None:
        """Box resets "keep this user's content available" when an account is made active again."""
        self.users[user_id]["status"] = status
        self.users[user_id]["is_collaborated_content_available_when_owner_inactive"] = keep_available and status == "inactive"

    def delete_user(self, user_id: str) -> None:
        self.users.pop(user_id)
        for members in self.memberships.values():
            if user_id in members:
                members.remove(user_id)

    def add_group(self, group_id: str, name: str, member_ids: tuple[str, ...] = ()) -> None:
        self.groups[group_id] = {"type": "group", "id": group_id, "name": name, "group_type": "managed_group"}
        self.memberships[group_id] = list(member_ids)

    def add_folder(self, folder_id: str, name: str, owner: str, parent: str = ROOT_ID) -> None:
        self.items[folder_id] = {
            "type": "folder", "id": folder_id, "name": name, "owner": owner, "parent": parent,
            "created_at": "2024-01-01T00:00:00Z", "modified_at": "2024-01-02T00:00:00Z", "etag": "0",
        }

    def add_file(
        self,
        file_id: str,
        name: str,
        owner: str,
        parent: str = ROOT_ID,
        shared_link_access: str | None = None,
        modified_at: str = "2024-02-01T00:00:00Z",
        etag: str = "0",
        classification: str | None = None,
    ) -> None:
        self.items[file_id] = {
            "type": "file", "id": file_id, "name": name, "owner": owner, "parent": parent, "size": 1024,
            "sha1": f"sha-{file_id}", "etag": etag, "created_at": "2024-01-01T00:00:00Z", "modified_at": modified_at,
            "shared_link_access": shared_link_access,
        }
        self.classify(file_id, classification)

    def classify(self, item_id: str, label: str | None) -> None:
        """Applies (or, with None, removes) a Box Shield classification; it moves neither the etag nor modified_at."""
        self.items[item_id]["classification"] = (
            {"name": label, "definition": f"{label} data", "color": "#FF0000"} if label is not None else None
        )

    def collaborate(
        self, item_id: str, user_id: str, role: str = "viewer", kind: str = "user", *, status: str = "accepted",
        access_only: bool = False, expires_at: datetime | None = None,
    ) -> str:
        """``access_only``: the grantee opens the item and what is under it, but it is not in their All Files.
        ``status`` pending: an invite not yet accepted, which grants nothing. ``expires_at``: its end date
        (``remove_ended`` does what Box does then)."""
        self._collab_seq += 1
        collab_id = f"collab-{self._collab_seq}"
        if kind == "group":
            accessible_by = {"type": "group", "id": user_id, "name": self.groups[user_id]["name"]}
        else:
            accessible_by = {"type": "user", "id": user_id, "login": self.users[user_id]["login"], "name": self.users[user_id]["name"]}
        self.collaborations.setdefault(item_id, []).append(
            {"type": "collaboration", "id": collab_id, "role": role, "status": status, "accessible_by": accessible_by,
             "is_access_only": access_only, "expires_at": None}
        )
        self.end_on(collab_id, expires_at)
        return collab_id

    def end_on(self, collab_id: str, when: datetime | None) -> None:
        """Set, move or remove a collaboration's end date, as its item's owner does (the test logs the event, if any).
        Box answers it as ``expires_at``, ISO 8601 with an offset, null when none
        (https://developer.box.com/reference/resources/collaboration/)."""
        for collabs in self.collaborations.values():
            for collab in collabs:
                if collab["id"] == collab_id:
                    collab["expires_at"] = when.isoformat(timespec="seconds") if when is not None else None

    def remove_ended(self, now: datetime) -> list[str]:
        """What Box does at a collaboration's end date: "the collaboration will be automatically removed from the item"
        (https://developer.box.com/reference/post-collaborations/), and no event is logged. Returns the ids removed."""
        removed = []
        for item_id, collabs in self.collaborations.items():
            ended = [c for c in collabs if c.get("expires_at") and datetime.fromisoformat(c["expires_at"]) <= now]
            removed.extend(c["id"] for c in ended)
            self.collaborations[item_id] = [c for c in collabs if c not in ended]
        return removed

    def add_event(self, event_type: str, source: dict[str, Any], **extra: object) -> None:
        staged = len(self.events)
        self.events.append({
            "type": "event", "event_id": f"evt-{staged + 1}", "event_type": event_type,
            "created_at": (EVENTS_START + timedelta(seconds=staged)).strftime("%Y-%m-%dT%H:%M:%SZ"), "source": source,
            **extra,
        })

    def flip(self, path: str, as_user: str | None, callback: Any) -> None:  # noqa: ANN401
        """Run ``callback`` once, when the first request for ``path`` as ``as_user`` arrives, before Box answers it: a
        change that lands in the middle of a run."""
        self._flips.append((path, as_user, callback))

    def trash(self, item_id: str) -> None:
        """Move an item and everything under it to the trash."""
        below, grew = {item_id}, True
        while grew:
            more = {i for i, it in self.items.items() if it["parent"] in below} - below
            below |= more
            grew = bool(more)
        for i in below:
            self.trash_bin[i] = self.items.pop(i)
        self.trashed_roots.add(item_id)

    def fail(
        self, method: str, path: str, status: int, times: int = 1, headers: dict[str, str] | None = None,
        as_user: str | None = None, query: dict[str, str] | None = None, code: str = "staged failure",
    ) -> None:
        """Answer the next ``times`` matching requests with ``status`` and Box error ``code`` (then behave normally)."""
        self.faults.append(Fault(method.upper(), path, status, times, headers or {}, as_user, query, code))

    def refuse_content(self, code: str, status: int = 403, *, as_user: str | None = None, after: int = 0) -> None:
        """Box refuses every read of a file, a folder (All Files among them) or a list of collaborators because of who asks:
        the app, whoever it acts as, or one account (``as_user``). ``after``: that many such reads still get through."""
        self._content_refused[as_user] = [status, code, after]

    def allow_content(self) -> None:
        self._content_refused.clear()

    def hold(self, method: str, path: str, query: dict[str, str] | None = None) -> tuple[threading.Event, threading.Event]:
        """Stall the next matching request until ``release`` is set; ``reached`` is set when it arrives."""
        reached, release = threading.Event(), threading.Event()
        with self._lock:
            self._holds.append((method.upper(), path, query or {}, reached, release))
        return reached, release

    def expire(self, token: str) -> None:
        """Box stops accepting ``token``; the SDK must fetch a new one."""
        self.valid_tokens.discard(token)

    def expire_on(self, method: str, path: str) -> None:
        """The next matching request finds its token expired, so the expiry lands in the middle of a run."""
        self._expire_on.append((method.upper(), path))

    def deactivate(self, user_id: str) -> None:
        self.deactivated.add(user_id)

    def drop(self, path: str, times: int) -> None:
        """The next ``times`` requests for ``path`` lose their connection before Box answers."""
        self._drops[path] = times

    def fail_first_with(self, error: Exception, path_prefix: str, together: int = 1) -> None:
        """The first request of each path under ``path_prefix`` raises ``error`` before Box answers (a TLS session
        dropped, say); the first ``together`` of them wait for each other, so they fail at the same moment."""
        self._first_fail = (path_prefix, error, threading.Barrier(together) if together > 1 else None, set())

    def refuse_app_from(self, method: str, path: str, as_user: str | None = None, then: Any = None) -> None:  # noqa: ANN401
        """From the first matching request on, Box refuses every token it holds or issues: the app is shut out.
        ``then`` runs once at that moment (a test moving the clock, say)."""
        self._refuse_from = (method.upper(), path, as_user, then)

    def throttle(self, seconds: float, retry_after: str = "1") -> None:
        """Every API call is answered 429 with ``Retry-After`` for the next ``seconds``."""
        self._throttle_retry_after = retry_after
        self._throttle_until = time.monotonic() + seconds

    def gate(self, parties: int) -> None:
        """The next ``parties`` API calls wait for each other, so all of them reach Box before any is answered."""
        self._gate = threading.Barrier(parties)
        self._gate_left = parties

    # ---- inspecting traffic ------------------------------------------------------

    def calls(self, method: str, path: str) -> list[SeenRequest]:
        return [r for r in self.requests if r.method == method.upper() and r.path == path]

    @property
    def stream_head(self) -> str:
        return str(len(self.events))

    # ---- transport ---------------------------------------------------------------

    def close(self) -> None:
        self.closed += 1

    def send(self, request: requests.PreparedRequest, **kwargs: object) -> requests.Response:
        with self._lock:
            self.in_flight += 1
            self.peak_in_flight = max(self.peak_in_flight, self.in_flight)
        try:
            return self._send(request, **kwargs)
        finally:
            with self._lock:
                self.in_flight -= 1

    def _send(self, request: requests.PreparedRequest, **kwargs: object) -> requests.Response:
        url = urlparse(request.url)
        query = {k: v[0] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
        auth = request.headers.get("Authorization", "")
        token = auth[len("Bearer "):] if auth.startswith("Bearer ") else None
        as_user = request.headers.get("As-User")
        with self._lock:
            flip = next((f for f in self._flips if f[0] == url.path and f[1] == as_user), None)
            if flip is not None:
                self._flips.remove(flip)
        if flip is not None:
            flip[2]()
        first_fail = self._first_fail
        if first_fail is not None and url.path.startswith(first_fail[0]):
            with self._lock:
                first = url.path not in first_fail[3]
                if first:
                    first_fail[3].add(url.path)
                    self.requests.append(SeenRequest(request.method, url.path, query, as_user, token))
            if first:
                if first_fail[2] is not None:
                    first_fail[2].wait(timeout=20)
                raise first_fail[1]
        if url.path != "/oauth2/token":
            with self._lock:
                gate = self._gate if self._gate_left > 0 else None
                self._gate_left -= 1 if gate else 0
            if gate:
                gate.wait(timeout=10)
        with self._lock:
            held = next(
                (h for h in self._holds
                 if h[0] == request.method and h[1] == url.path and all(query.get(k) == v for k, v in h[2].items())),
                None,
            )
            if held:
                self._holds.remove(held)
        if held:
            held[3].set()
            held[4].wait(timeout=10)
        with self._lock:
            self.requests.append(SeenRequest(request.method, url.path, query, as_user, token, timeout=kwargs.get("timeout")))
            if self._refuse_from is not None and (request.method, url.path, as_user) == self._refuse_from[:3]:
                then = self._refuse_from[3]
                self._refuse_from = None
                self.refused_at = len(self.requests) - 1
                self.refuse_tokens = True
                self.valid_tokens.clear()
                if then is not None:
                    then()
            if self._drops.get(url.path, 0) > 0:
                self._drops[url.path] -= 1
                raise requests.ConnectionError("connection reset by peer")
            if url.path != "/oauth2/token" and time.monotonic() < self._throttle_until:
                return self._error(request, 429, "rate_limit_exceeded", {"Retry-After": self._throttle_retry_after})
            if (request.method, url.path) in self._expire_on:
                self._expire_on.remove((request.method, url.path))
                self.valid_tokens.discard(token or "")
            if url.path != "/oauth2/token" and token not in self.valid_tokens:
                return self._error(request, 401, "unauthorized")
            if as_user in self.deactivated:
                return self._error(request, 401, "unauthorized", message="Unauthorized - User has been deactivated")
            if as_user == self.service_account:
                # Box refuses As-User with the caller's own id.
                return self._error(request, 403, "access_denied_insufficient_permissions")
            for fault in self.faults:
                if (
                    fault.remaining > 0
                    and fault.method == request.method
                    and fault.path == url.path
                    and (fault.as_user is None or fault.as_user == as_user)
                    and all(query.get(k) == v for k, v in (fault.query or {}).items())
                ):
                    fault.remaining -= 1
                    return self._error(request, fault.status, fault.code, fault.headers)
            if url.path == "/oauth2/token":
                return self._issue_token(request)
            if url.path.startswith(("/2.0/files/", "/2.0/folders/")):
                refusals = [r for who, r in self._content_refused.items() if who in (None, as_user)]
                for refusal in refusals:
                    if refusal[2] <= 0:
                        return self._error(request, refusal[0], refusal[1])
                    refusal[2] -= 1
            if as_user and (as_user in self.refuse_as_user or self.users.get(as_user, {}).get("status") == "inactive"):
                return self._error(request, 401, "unauthorized", message=DEACTIVATED)
            return self._route(request, url.path, query, as_user or self.service_account)

    def _issue_token(self, request: requests.PreparedRequest) -> requests.Response:
        body = request.body.decode() if isinstance(request.body, bytes) else (request.body or "")
        form = {k: v[0] for k, v in parse_qs(body).items()}
        self.token_forms.append(form)
        token = f"tok-{len(self.token_forms)}"
        if not self.refuse_tokens:
            self.valid_tokens.add(token)
        return self._json(request, {"access_token": token, "expires_in": self.token_lifetime, "token_type": "bearer",
                                    "restricted_to": []})

    def _route(self, request: requests.PreparedRequest, path: str, q: dict[str, str], viewer: str) -> requests.Response:
        self._cap = self.page_cap.get(path, self.max_page)
        parts = path.strip("/").split("/")
        if parts[0] != "2.0" or request.method != "GET":
            return self._error(request, 404, "not_found")
        rest = parts[1:]
        match rest:
            case ["users", "me"]:
                return self._json(request, {"type": "user", "id": self.service_account, "login": "svc@boxdevedition.com", "name": "PipesHub"})
            case ["users"]:
                return self._users(request, q)
            case ["shared_items"]:
                said = request.headers.get("BoxApi") or request.headers.get("boxapi") or ""
                link = said.removeprefix("shared_link=") if said.startswith("shared_link=") else ""
                item_id, access = self.shared_links.get(link, ("", ""))
                item = self.items.get(item_id)
                if item is None or (access != "open" and not self._visible(item_id, viewer)):
                    return self._error(request, 404, "not_found")
                return self._json(request, self._only(self._render(item, viewer), q))
            case ["users", user_id]:
                user = self.users.get(user_id)
                return self._json(request, self._user_fields(user, q)) if user else self._error(request, 404, "not_found")
            case ["groups"]:
                return self._json(request, self._offset_page(
                    [g for g_id, g in self.groups.items() if g_id not in self.unlisted_groups], q))
            case ["groups", group_id, "memberships"]:
                if group_id not in self.groups:
                    # Box answers 404 for a group it has deleted.
                    return self._error(request, 404, "not_found")
                members = [
                    {"type": "group_membership", "id": f"m-{group_id}-{uid}", "role": "member",
                     "user": {"type": "user", "id": uid, "login": self.users[uid]["login"], "name": self.users[uid]["name"]},
                     "group": {"type": "group", "id": group_id, "name": self.groups[group_id]["name"]}}
                    for uid in self.memberships.get(group_id, [])
                ]
                return self._json(request, self._offset_page(members, q))
            case ["folders", folder_id]:
                if folder_id == ROOT_ID:
                    return self._json(request, self._root(viewer))
                return self._item_or_404(request, folder_id, "folder", viewer)
            case ["folders", folder_id, "items"]:
                if folder_id != ROOT_ID and not self._visible(folder_id, viewer):
                    return self._error(request, 404, "not_found")
                if folder_id == ROOT_ID:
                    # A user's root holds their own top-level items and every folder or file shared with them.
                    children = [
                        self._render(i, viewer) for i in self.items.values()
                        if (i["parent"] == ROOT_ID and i["owner"] == viewer)
                        or (i["owner"] != viewer and self._collaborator(i["id"], viewer, at_root=True) and not self._hidden(i))
                    ]
                else:
                    children = [self._render(i, viewer) for i in self.items.values() if i["parent"] == folder_id]
                # Box lists a folder's items by type first: folders, then files, then web links.
                children.sort(key=lambda c: {"folder": 0, "file": 1}.get(c.get("type"), 2))
                listed = [self._only(c, q) for c in children]
                if q.get("usemarker", "").lower() == "true":
                    return self._json(request, self._marker_page(listed, q))
                if int(q.get("offset", 0)) > MAX_ITEMS_OFFSET:
                    return self._error(request, 400, "bad_request")
                return self._json(request, self._offset_page(listed, q))
            case ["files", file_id]:
                return self._item_or_404(request, file_id, "file", viewer, q)
            case ["files", file_id, "content"]:
                if not self._visible(file_id, viewer):
                    return self._error(request, 404, "not_found")
                # Box logs a DOWNLOAD for every redirect it answers here, followed or not (seen on a live enterprise).
                item = self.items[file_id]
                self.add_event("DOWNLOAD", {
                    "item_type": "file", "item_id": file_id, "item_name": item["name"],
                    "parent": {"type": "folder", "id": item["parent"]}, "owned_by": self._mini_user(item["owner"]),
                }, created_by=self._mini_user(viewer))
                return self._response(request, 302, None, {"Location": f"https://dl.boxcloud.test/d/{file_id}"})
            case ["files" | "folders", item_id, "trash"]:
                if item_id not in self.trashed_roots or item_id not in self.trash_bin:
                    return self._error(request, 404, "not_found")
                return self._json(request, self._only({**self._render(self.trash_bin[item_id], viewer),
                                                       "item_status": "trashed"}, q))
            case ["files" | "folders", item_id, "collaborations"]:
                if not self._visible(item_id, viewer):
                    return self._error(request, 404, "not_found")
                return self._json(request, self._marker_page(self.collaborations.get(item_id, []), q))
            case ["collaborations", collab_id]:
                for item_id, collabs in self.collaborations.items():
                    for c in collabs:
                        if c["id"] == collab_id:
                            return self._json(request, {**c, "item": {"type": self.items[item_id]["type"], "id": item_id}})
                return self._error(request, 404, "not_found")
            case ["search"]:
                return self._search(request, q, viewer)
            case ["events"]:
                if q.get("stream_type") == "admin_logs_streaming" and q.get("stream_position") in self.rejected_positions:
                    # As the simulator answers a position Box no longer holds (connectors-simulator routes.events).
                    return self._error(request, 400, "bad_request", message="Invalid stream_position")
                return self._json(request, self._events(q))
        return self._error(request, 404, "not_found")

    # ---- Box semantics -----------------------------------------------------------

    def _search(self, request: requests.PreparedRequest, q: dict[str, str], viewer: str) -> requests.Response:
        """GET /search: items whose name holds every word of ``query`` (any case), of ``type`` when given; the whole
        enterprise for ``scope=enterprise_content`` (403 unless ``enterprise_search``), else what the caller can see.
        Pages by offset; ``fields`` as elsewhere."""
        words = (q.get("query") or "").lower().split()
        if not words:
            return self._error(request, 400, "bad_request")
        if (q.get("query") or "").lstrip().startswith("NOT "):
            # Box: a query that only excludes ("NOT x") is refused.
            return self._error(request, 400, "bad_request")
        limit = int(q.get("limit", self.default_page))
        if int(q.get("offset", 0)) % max(limit, 1):
            # Box: a search's offset must be a multiple of its limit.
            return self._error(request, 400, "bad_request")
        everyone = q.get("scope") == "enterprise_content"
        if everyone and not self.enterprise_search:
            return self._error(request, 403, "access_denied_insufficient_permissions")
        hits = [
            self._only(self._render(i, None if everyone else viewer), q) for i in sorted(self.items.values(), key=lambda i: i["id"])
            if (not q.get("type") or i["type"] == q["type"]) and all(w in i["name"].lower() for w in words)
            and i["id"] not in self.trash_bin and (everyone or self._visible(i["id"], viewer))
        ]
        if everyone and self.enterprise_search_empty:
            return self._json(request, {**self._offset_page([], q)})
        if everyone and self.enterprise_search_hidden:
            return self._json(request, {**self._offset_page(hits, q), "entries": []})
        return self._json(request, self._offset_page(hits, q))

    def _users(self, request: requests.PreparedRequest, q: dict[str, str]) -> requests.Response:
        """GET /users: offsets up to 10,000, or markers with ``usemarker``; ``user_type=managed`` is every user here.
        ``fields`` answers the mini fields plus those asked for; without it, the standard set, which has no User--Full
        field such as the keep-available setting."""
        users = [
            {**u, "status": self.listed_as.get(u["id"], u["status"])} for u in self.users.values()
            if (u["id"] in self.external_users) == (q.get("user_type") == "external")
        ]
        if term := q.get("filter_term", "").lower():
            # Box matches the start of the name or the login.
            users = [u for u in users if str(u.get("name") or "").lower().startswith(term)
                     or str(u.get("login") or "").lower().startswith(term)]
        entries = [self._user_fields(u, q) for u in users]
        if q.get("usemarker", "").lower() == "true" and term:
            # What Box does: with ``filter_term`` set, every page is the first one and names the same marker.
            limit = min(int(q.get("limit", self.default_page)), self._cap)
            return self._json(request, {"entries": [self._user_fields(u, q) for u in users][:limit], "limit": limit,
                                        "next_marker": "same-marker"})
        if q.get("usemarker", "").lower() == "true":
            limit = min(int(q.get("limit", self.default_page)), self._cap)
            start = int(q.get("marker") or 0)
            end = start + limit
            # Like Box, the last page names a marker too (it leads to an empty page).
            return self._json(request, {"entries": entries[start:end], "limit": limit,
                                        "next_marker": str(end) if end <= len(entries) else None})
        if int(q.get("offset", 0)) > MAX_USERS_OFFSET:
            return self._error(request, 400, "bad_request")
        return self._json(request, self._offset_page(entries, q))

    @staticmethod
    def _user_fields(user: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        """``fields`` answers the mini fields plus those asked for; without it, the standard set, which has no User--Full
        field such as the keep-available setting."""
        if q.get("fields"):
            wanted = {*q["fields"].split(","), "type", "id"}
            return {k: v for k, v in user.items() if k in wanted}
        return {k: v for k, v in user.items() if k != "is_collaborated_content_available_when_owner_inactive"}

    def _hidden(self, item: dict[str, Any]) -> bool:
        """Box hides an inactive owner's content from its collaborators unless the owner is kept available."""
        owner = self.users.get(item["owner"])
        return bool(owner and owner["status"] == "inactive"
                    and not owner.get("is_collaborated_content_available_when_owner_inactive"))

    def _collaborator(self, item_id: str, viewer: str, *, at_root: bool = False) -> bool:
        """An accepted collaboration of the viewer on the item (or, with ``resolves_groups``, of a group the viewer is
        in); at the viewer's root, not an access-only one."""
        groups = {g for g, members in self.memberships.items() if viewer in members} if self.resolves_groups else set()
        return any(
            (c["accessible_by"]["id"] == viewer
             or (c["accessible_by"]["type"] == "group" and c["accessible_by"]["id"] in groups))
            and c.get("status", "accepted") == "accepted"
            and not (at_root and c.get("is_access_only"))
            for c in self.collaborations.get(item_id, [])
        )

    def _visible(self, item_id: str, viewer: str) -> bool:
        item = self.items.get(item_id)
        if item is None:
            return False
        if item["owner"] != viewer and self._hidden(item):
            return False
        node: dict[str, Any] | None = item
        while node is not None:
            if node["owner"] == viewer:
                return True
            if self._collaborator(node["id"], viewer):
                return True
            node = self.items.get(node["parent"])
        return False

    def _root(self, viewer: str) -> dict[str, Any]:
        return {
            "type": "folder", "id": ROOT_ID, "name": "All Files", "etag": None,
            "created_at": "2023-12-01T00:00:00Z", "modified_at": "2024-01-05T00:00:00Z",
            "path_collection": {"total_count": 0, "entries": []},
            "owned_by": self._mini_user(viewer),
        }

    def _mini_user(self, user_id: str) -> dict[str, Any]:
        user = self.users.get(user_id, {"id": user_id, "login": f"{user_id}@box.test", "name": user_id})
        return {"type": "user", "id": user["id"], "login": user["login"], "name": user["name"]}

    def _path(self, item: dict[str, Any], viewer: str | None = None) -> dict[str, Any]:
        """The folders above ``item`` as ``viewer`` sees them: a collaborator's path starts at the shared folder."""
        chain = []
        shared_view = viewer is not None and item["owner"] != viewer
        if shared_view and self._collaborator(item["id"], viewer):
            parent = ROOT_ID
        else:
            parent = item["parent"]
        while parent != ROOT_ID and parent in self.items:
            folder = self.items[parent]
            chain.insert(0, {"type": "folder", "id": folder["id"], "name": folder["name"], "etag": "0"})
            if shared_view and self._collaborator(folder["id"], viewer):
                break
            parent = folder["parent"]
        chain.insert(0, {"type": "folder", "id": ROOT_ID, "name": "All Files"})
        return {"total_count": len(chain), "entries": chain}

    def _shared_here_or_above(self, item: dict[str, Any]) -> bool:
        node: dict[str, Any] | None = item
        while node is not None:
            if self.collaborations.get(node["id"]):
                return True
            node = self.items.get(node["parent"])
        return False

    def _render(self, item: dict[str, Any], viewer: str | None = None) -> dict[str, Any]:
        out = {k: v for k, v in item.items() if k not in {"owner", "parent", "shared_link_access"}}
        out["path_collection"] = self._path(item, viewer)
        out["owned_by"] = self._mini_user(item["owner"]) if item["id"] not in self.unnamed_owners else None
        if self.reports_has_collaborations:
            # Live: true for an item that only inherits a collaboration from a folder above it.
            out["has_collaborations"] = self._shared_here_or_above(item)
        out["item_status"] = "active"
        if item["type"] == "file":
            out.setdefault("file_version", {"type": "file_version", "id": f"v-{item['id']}-{item.get('version', 1)}"})
            out.setdefault("content_modified_at", item["modified_at"])
        access = item.get("shared_link_access")
        out["shared_link"] = (
            {"url": f"https://app.box.test/s/{item['id']}", "access": access, "effective_access": access,
             "effective_permission": "can_download", "is_password_enabled": False, "download_count": 0, "preview_count": 0}
            if access else None
        )
        return out

    def _item_or_404(
        self, request: requests.PreparedRequest, item_id: str, kind: str, viewer: str, q: dict[str, str] | None = None
    ) -> requests.Response:
        item = self.items.get(item_id)
        if item is None or item["type"] != kind or not self._visible(item_id, viewer):
            return self._error(request, 404, "not_found")
        return self._json(request, self._only(self._render(item, viewer), q or {}))

    @staticmethod
    def _only(item: dict[str, Any], q: dict[str, str]) -> dict[str, Any]:
        """Box's ``fields``: only the fields asked for, plus the mini fields; without it, the standard set, which
        has no ``classification`` (a full-only field)."""
        if not q.get("fields"):
            return {k: v for k, v in item.items() if k != "classification"}
        wanted = {*q["fields"].split(","), "type", "id", "etag"}
        return {k: v for k, v in item.items() if k in wanted}

    def _offset_page(self, entries: list[dict[str, Any]], q: dict[str, str]) -> dict[str, Any]:
        limit = min(int(q.get("limit", self.default_page)), self._cap)
        offset = int(q.get("offset", 0))
        return {"total_count": len(entries), "limit": limit, "offset": offset, "entries": entries[offset:offset + limit]}

    def _marker_page(self, entries: list[dict[str, Any]], q: dict[str, str]) -> dict[str, Any]:
        limit = min(int(q.get("limit", self.default_page)), self._cap)
        start = int(q.get("marker") or 0)
        end = start + limit
        return {"limit": limit, "entries": entries[start:end], "next_marker": str(end) if end < len(entries) else None}

    def _events(self, q: dict[str, str]) -> dict[str, Any]:
        position = q.get("stream_position", "0")
        if position == "now":
            return {"chunk_size": 0, "next_stream_position": self.stream_head, "entries": []}
        start = int(position)
        wanted = set(q["event_type"].split(",")) if q.get("event_type") and self.filters_event_types else None
        matching = [
            (i, e) for i, e in enumerate(self.events)
            if i >= start and (wanted is None or e["event_type"] in wanted)
        ][: min(int(q.get("limit", self.default_page)), self._cap)]
        entries = [e for _, e in matching]
        next_position = str(matching[-1][0] + 1) if matching else self.stream_head
        return {"chunk_size": len(entries), "next_stream_position": next_position, "entries": entries}

    # ---- responses ---------------------------------------------------------------

    def _json(self, request: requests.PreparedRequest, payload: object) -> requests.Response:
        return self._response(request, 200, payload)

    def _error(
        self, request: requests.PreparedRequest, status: int, code: str, headers: dict[str, str] | None = None,
        message: str | None = None,
    ) -> requests.Response:
        body = {"type": "error", "status": status, "code": code, "message": message or code.replace("_", " "),
                "request_id": "req-1"}
        return self._response(request, status, body, headers)

    @staticmethod
    def _response(request: requests.PreparedRequest, status: int, payload: object, headers: dict[str, str] | None = None) -> requests.Response:
        response = requests.Response()
        response.status_code = status
        response.headers = CaseInsensitiveDict({"Content-Type": "application/json", **(headers or {})})
        response._content = json.dumps(payload).encode() if payload is not None else b""
        response.encoding = "utf-8"
        response.url = request.url
        response.request = request
        response.reason = str(status)
        return response


class FakeBoxRecordsDb:
    """In-memory stand-in for ``DataSourceEntitiesProcessor``.

    Mirrors the real processor's write semantics where they matter: record
    permissions are added to what is stored (``on_new_records`` never removes an
    edge), a group permission or a "Shared with me" link is dropped when that
    group is not stored yet, and ``on_new_user_groups`` replaces a stored group's
    members with the list it is given. ``withdraw_app_user_access`` unlinks the
    users and, with ``drop_grants``, removes their own grants, as the graph does.
    Only the methods the Box connector calls are implemented; ``failing`` names
    methods that raise as if the database were down.
    """

    async def skips_permission_writes(self, connector_id: str | None) -> bool:
        return False  # licensed: the licence gate has its own tests

    def __init__(self, org_id: str = "org-1", *, inherit_at_write: bool = False) -> None:
        self.org_id = org_id
        self.access_limit: str | None = None  # the licence's
        # With ``inherit_at_write``, what a record inherits from is fixed when it is written, as the graph's edges are
        # (``inherits``), not worked out when it is read: a write order the processor does not mend shows.
        self.inherit_at_write = inherit_at_write
        self.inherits: dict[str, tuple[str, str] | None] = {}
        # Records a platform full sync's unlink took, as the graph providers do: the node stays (found by its external
        # id, and under its stored parent), its edges go: no grant, nothing inherited, no owner or drive link.
        self.unlinked: set[str] = set()
        # A user node outlives its link: email to the id it was first stored under.
        self.user_ids: dict[str, str] = {}
        self.records: dict[str, Any] = {}
        self.permissions: dict[str, dict[str, Any]] = {}
        self.record_groups: dict[str, Any] = {}
        self.record_group_permissions: dict[str, list[Any]] = {}
        # (email, drop_grants) per withdrawn user, in order.
        self.withdrawn: list[tuple[str, bool]] = []
        self.seen: FullSyncSeen | None = None
        # The connectors whose next sync was made a full one (``owe_full_sync``), one entry per ask.
        self.full_syncs_owed: list[str] = []
        self.app_users: dict[str, Any] = {}
        # The PipesHub user who set up the connector (get_app_creator_user), with an ``email``; None when unknown.
        self.creator: Any = None
        self.active_emails: set[str] = set()
        self.user_groups: dict[str, Any] = {}
        self.group_members: dict[str, list[str]] = {}
        self.deleted_groups: list[str] = []
        self.deleted_records: list[str] = []
        self.removed_access: list[tuple[str, str]] = []
        # (record external id, principal type, principal node id) per provisional removal, in order.
        self.removed_principals: list[tuple[str, str, str]] = []
        self.record_batches: list[list[Any]] = []
        self.reindexed: list[Any] = []
        self.fail_lookup_for: set[str] = set()
        # Lookups that fail as the stores' do: None unless the caller asks for the failure (``raise_on_error``).
        self.fail_lookup_softly_for: set[str] = set()
        self.fail_active_users = False
        self.failing: set[str] = set()
        # Lookups that answer None whatever is stored, as a store whose read comes back empty.
        self.answers_empty: set[str] = set()
        # Record ids whose record node is stored but whose file node is not.
        self.missing_file_nodes: set[str] = set()
        self.fail_write_for: set[str] = set()
        # True: every write of a record linked to a "Shared with me" group fails too (a collaborator's own reads).
        self.fail_shared_with_me_writes = False
        # What a failed write's error says. A store's driver quotes the values it was given, emails among them.
        self.write_error_text = "database unavailable (on_new_records)"
        self.fail_group_write_for: set[str] = set()
        self.fail_group_delete_for: set[str] = set()
        self.shared_links: dict[str, set[str]] = {}
        # The stored drive each record's node names (``recordGroupId``).
        self.named: dict[str, str | None] = {}
        # A drive a record is still in though its node names it no more, and whether it inherits from that drive too.
        self.stays_in: dict[str, tuple[str, bool]] = {}
        # "fail": report a failed cascade without raising, as the graph providers do;
        # "partial": remove only the given roots, then report failure (a cascade that committed partway).
        self.cascade_mode: str | None = None

    def _check(self, method: str) -> None:
        if method in self.failing:
            raise RuntimeError(f"database unavailable ({method})")

    def live(self, external_id: str) -> bool:
        """Stored with its edges: not unlinked by a platform full sync (whose node stays)."""
        return external_id in self.records and external_id not in self.unlinked

    def unlink(self, external_id: str) -> None:
        """``unlink_nodes_missed_by_full_sync`` for one record: every edge goes, the node stays."""
        self.unlinked.add(external_id)
        self.permissions[external_id] = {}
        self.stays_in.pop(external_id, None)
        self.inherits.pop(external_id, None)

    def access(self, external_id: str) -> set[str]:
        """Who can reach a record directly: user emails and group ids."""
        return {p.email if p.entity_type.value == "USER" else p.external_id for p in self.permissions.get(external_id, {}).values()}

    def _in_other_group(self, record: Record, parent: Record) -> bool:
        """``DataSourceEntitiesProcessor._parent_in_other_group``: each in a stored record group, and not the same one; or the
        record names one that is not stored, and its parent does not name it too."""
        mine, theirs = record.external_record_group_id, parent.external_record_group_id
        if mine in self.record_groups:
            return theirs in self.record_groups and mine != theirs
        return bool(mine) and mine != theirs

    def _inherited(self, record: Record) -> tuple[str, str] | None:
        """What a record inherits from: ("parent", its external id), ("group", the external group id) or None. Nothing
        for a record written with ``inherit_permissions`` off; else its parent record when that is in the same record
        group (or either has none), else its own record group (``_in_other_group``: a parent of another group
        lists the record but lends it no audience). With ``inherit_at_write``, as it was when the record was written."""
        if self.inherit_at_write:
            return self.inherits.get(record.external_record_id)
        if not record.inherit_permissions or record.external_record_id in self.unlinked:
            return None
        parent = self.records.get(record.parent_external_record_id or "")
        if parent is not None and not self._in_other_group(record, parent):
            return ("parent", parent.external_record_id)
        return ("group", record.external_record_group_id or "")

    def _inherits_when_written(self, record: Record) -> tuple[str, str] | None:
        """The processor's choice when it writes a record: its parent when stored in the same group, or not stored yet
        (a placeholder stands in, and lends nothing until it syncs), else its group."""
        if not record.inherit_permissions:
            return None
        parent_id = record.parent_external_record_id
        if parent_id:
            parent = self.records.get(parent_id)
            if parent is None or not self._in_other_group(record, parent):
                return ("parent", parent_id)
        return ("group", record.external_record_group_id) if record.external_record_group_id else None

    def readable(self, email: str) -> set[str]:
        """The records a PipesHub user reads through this connector, as the graph's access query finds them: only a
        linked user passes the connector's gate; a record is read through a grant to the user, to a group they are a
        member of or to the organization, on it or on what it inherits from (``_inherited``). A "Shared with me" link
        grants nothing for Box."""
        email = email.lower()
        if email not in self.app_users:
            return set()
        groups = {gid for gid, members in self.group_members.items() if email in [m.lower() for m in members]}

        def granted(permissions: list[Any]) -> bool:
            return any(
                (p.entity_type.value == "USER" and (p.email or "").lower() == email)
                or (p.entity_type.value == "GROUP" and p.external_id in groups)
                or p.entity_type.value == "ORG"
                for p in permissions
            )

        def reads(record: Record, depth: int = 0) -> bool:
            if record.external_record_id in self.unlinked:
                return False
            if granted(list(self.permissions.get(record.external_record_id, {}).values())):
                return True
            drive, inherits = self.stays_in.get(record.external_record_id, ("", False))
            if inherits and granted(self.record_group_permissions.get(drive, [])):
                return True
            if self.inherit_at_write:
                target = self.inherits.get(record.external_record_id)
                if target is None:
                    return False
                if target[0] == "parent":
                    parent = self.records.get(target[1])
                    return parent is not None and depth < 64 and reads(parent, depth + 1)
                return granted(self.record_group_permissions.get(target[1], []))
            if not record.inherit_permissions:
                return False
            parent = self.records.get(record.parent_external_record_id or "")
            if parent is not None and not self._in_other_group(record, parent):
                return depth < 64 and reads(parent, depth + 1)
            return granted(self.record_group_permissions.get(record.external_record_group_id or "", []))

        return {external_id for external_id, record in self.records.items() if reads(record)}

    async def get_users_with_permission_to_node(
        self, node_id: str, node_collection: str, *, raise_on_error: bool = False,
    ) -> list[Any]:
        """The users holding a grant on the record or on a record it inherits from (up to 8 records up), as the graph
        providers answer: every user node with such a grant, active in PipesHub or not (the Neo4j and ArangoDB queries
        filter nothing on it)."""
        self._check("get_users_with_permission_to_node")
        record = next((r for r in self.records.values() if r.id == node_id), None)
        emails: set[str] = set()
        for _ in range(9):
            if record is None:
                break
            emails |= {(p.email or "").lower() for p in self.permissions.get(record.external_record_id, {}).values()
                       if p.entity_type.value == "USER"}
            target = self._inherited(record)
            record = self.records.get(target[1]) if target is not None and target[0] == "parent" else None
        return [u for e, u in self.app_users.items() if e in emails]

    async def get_groups_with_permission_to_node(
        self, node_id: str, node_collection: str, *, raise_on_error: bool = False,
    ) -> list[Any]:
        """The stored user groups holding a grant on the record itself, as the graph providers answer (no inherited
        ones; the organization is not a group)."""
        self._check("get_groups_with_permission_to_node")
        record = next((r for r in self.records.values() if r.id == node_id), None)
        if record is None:
            return []
        return [
            self.user_groups[p.external_id] for p in self.permissions.get(record.external_record_id, {}).values()
            if p.entity_type.value == "GROUP" and p.external_id in self.user_groups
        ]

    async def get_groups_with_access_to_record(self, record: Any) -> list[Any]:  # noqa: ANN401
        """The groups granted on the record and on the records above it, nearest first, as the processor answers."""
        groups: list[Any] = []
        node = record
        for _ in range(9):
            groups += [g for g in await self.get_groups_with_permission_to_node(node.id, "records") if g not in groups]
            node = self.records.get(node.parent_external_record_id or "")
            if node is None:
                break
        return groups

    async def get_grant_holder_collections(self, record_id: str) -> set[str]:
        """The collections of who holds a grant on the record itself."""
        self._check("get_grant_holder_collections")
        record = next((r for r in self.records.values() if r.id == record_id), None)
        collections = {"USER": "users", "GROUP": "groups", "ORG": "organizations"}
        return {
            collections.get(p.entity_type.value, p.entity_type.value.lower())
            for p in self.permissions.get(record.external_record_id, {}).values()
        } if record is not None else set()

    def begin_full_sync_run(self, connector_id: str) -> FullSyncSeen:
        self.seen = FullSyncSeen()
        return self.seen

    def full_sync_running(self, connector_id: str) -> bool:
        return self.seen is not None

    async def get_access_limit(self, connector_id: str) -> str | None:
        return self.access_limit

    def end_full_sync_run(self, connector_id: str, run: FullSyncSeen) -> None:
        self.seen = None

    async def owe_full_sync(self, connector_id: str) -> None:
        self._check("owe_full_sync")
        self.full_syncs_owed.append(connector_id)

    def _note_seen(self, collection: str, node_id: str) -> None:
        if self.seen is not None:
            self.seen.add(collection, node_id)

    def note_kept_records(self, connector_id: str, record_ids: list[str]) -> None:
        for record_id in record_ids:
            self._note_seen("records", record_id)

    async def note_kept_record_group(self, connector_id: str, external_group_id: str) -> None:
        self._check("note_kept_record_group")
        held = self.record_groups.get(external_group_id)
        if held is not None:
            self._note_seen("recordGroups", held.id)

    async def get_user_granted_records(self, connector_id: str, user_node_id: str) -> list[dict[str, Any]]:
        """The records the user (by node id) holds a grant of their own on."""
        self._check("get_user_granted_records")
        emails = {e for e, node in self.user_ids.items() if node == user_node_id}
        return [
            {"id": self.records[external_id].id, "externalRecordId": external_id, "recordType": "FILE"}
            for external_id, stored in self.permissions.items() if external_id in self.records and any(
                p.entity_type.value == "USER" and (p.email or "").lower() in emails for p in stored.values()
            )
        ]

    async def get_app_user_links(self, connector_id: str) -> list[Any]:
        self._check("get_app_user_links")
        return [SimpleNamespace(id=u.id, source_user_id=u.source_user_id) for u in self.app_users.values()]

    async def withdraw_app_user_access(self, connector_id: str, users: list[Any], *, drop_grants: bool = False) -> None:
        self._check("withdraw_app_user_access")
        if await self.skips_permission_writes(connector_id):
            return  # as the processor's: unlicensed, every link stays
        ids = {u.id for u in users if u.id}
        for email in [e for e, u in self.app_users.items() if u.id in ids]:
            self.app_users.pop(email)
            self.withdrawn.append((email, drop_grants))
            if not drop_grants:
                continue
            for stored in self.permissions.values():
                for key in [k for k, p in stored.items() if p.entity_type.value == "USER" and (p.email or "").lower() == email]:
                    stored.pop(key)
            for group_id, permissions in self.record_group_permissions.items():
                self.record_group_permissions[group_id] = [
                    p for p in permissions if not (p.entity_type.value == "USER" and (p.email or "").lower() == email)
                ]
            for group_id, members in self.group_members.items():
                self.group_members[group_id] = [m for m in members if m.lower() != email]

    def _owned(self, owner_emails: list[str], owned_group_ids: list[str] | None) -> list[str]:
        """The records whose stored owner has one of these emails, or that are in one of these record groups: a drive, or
        a "Shared with Me" they are linked to. As in the stores, a drive is found only when it is stored: a record that
        names a drive not stored belongs to no group."""
        owners = {e.lower() for e in owner_emails}
        groups = set(owned_group_ids or [])
        return [
            external_id for external_id, record in self.records.items()
            if external_id not in self.unlinked and (
                any((o.email or "").lower() in owners for o in record.owners or [])
                or record.external_record_group_id in groups & self.record_groups.keys()
                or self.stays_in.get(external_id, ("", False))[0] in groups
                or groups & self.shared_links.get(external_id, set())
            )
        ]

    async def remove_grants_on_records_owned_by(
        self, connector_id: str, owner_emails: list[str], owned_group_ids: list[str] | None = None,
    ) -> int:
        """Every grant on these owners' records (by stored owner or drive) goes, whoever holds it. Unlicensed, none."""
        self._check("remove_grants_on_records_owned_by")
        if await self.skips_permission_writes(connector_id):
            return 0
        removed = 0
        for external_id in self._owned(owner_emails, owned_group_ids):
            removed += len(self.permissions.get(external_id, {}))
            self.permissions[external_id] = {}
        return removed

    async def remove_grants_from_records(self, record_ids: list[str], connector_id: str) -> int:
        """Every grant on these records themselves goes, whoever holds it; what they inherit stays. Unlicensed, none."""
        self._check("remove_grants_from_records")
        if await self.skips_permission_writes(connector_id):
            return 0
        removed = 0
        for external_id in [e for e, r in self.records.items() if r.id in set(record_ids)]:
            removed += len(self.permissions.get(external_id, {}))
            self.permissions[external_id] = {}
        return removed

    async def get_records_owned_by(
        self, connector_id: str, owner_emails: list[str], owned_group_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        self._check("get_records_owned_by")
        return [
            {"externalRecordId": external_id, "mimeType": self.records[external_id].mime_type}
            for external_id in self._owned(owner_emails, owned_group_ids) if is_live_record(self.records[external_id])
        ]

    async def get_record_group_grantees(self, connector_id: str, external_group_ids: list[str]) -> dict[str, list[str]]:
        self._check("get_record_group_grantees")
        grantees: dict[str, list[str]] = {}
        for group_id in external_group_ids:
            holders = sorted({
                self.user_ids[p.email.lower()] for p in self.record_group_permissions.get(group_id, [])
                if p.entity_type.value == "USER" and p.email and p.email.lower() in self.user_ids
            })
            if holders:
                grantees[group_id] = holders
        return grantees

    async def get_record_by_external_id(
        self, connector_id: str, external_record_id: str, *, raise_on_error: bool = False,
    ) -> Record | None:
        """A base ``Record`` rebuilt from the stored node, as both graph providers return it.

        No file-only fields (``path``, ``is_file``, ``etag``); those come from ``get_file_record_by_id``.
        """
        from app.models.entities import Record

        if external_record_id in self.fail_lookup_for:
            raise RuntimeError(f"database unavailable for {external_record_id}")
        if external_record_id in self.fail_lookup_softly_for:
            if raise_on_error:
                raise RuntimeError(f"database unavailable for {external_record_id}")
            return None
        stored = self.records.get(external_record_id)
        if stored is None:
            return None
        return Record.from_arango_base_record(stored.to_arango_base_record())

    async def get_file_record_by_id(self, record_id: str) -> FileRecord | None:
        """A ``FileRecord`` rebuilt from the file and record nodes; None only when no file node is stored.

        A read that fails raises ``GraphQueryError``, as both providers do.
        """
        from app.exceptions.graph_db_exceptions import GraphQueryError
        from app.models.entities import FileRecord

        if "get_file_record_by_id" in self.failing:
            raise GraphQueryError(f"database unavailable (get_file_record_by_id {record_id})")
        stored = next((r for r in self.records.values() if r.id == record_id), None)
        if not isinstance(stored, FileRecord) or record_id in self.missing_file_nodes:
            return None
        return FileRecord.from_arango_record(stored.to_arango_record(), stored.to_arango_base_record())

    async def get_records_by_external_ids(self, connector_id: str, external_record_ids: list[str]) -> dict[str, Any]:
        found = {i: await self.get_record_by_external_id(connector_id, i, raise_on_error=True) for i in external_record_ids}
        return {i: r for i, r in found.items() if r is not None}

    async def get_records_by_parent(self, connector_id: str, parent_external_record_id: str) -> list[Any]:
        self._check("get_records_by_parent")
        return [r for r in self.records.values()
                if r.parent_external_record_id == parent_external_record_id and is_live_record(r)]

    async def on_new_records(self, records_with_permissions: list[tuple[Any, list[Any]]]) -> None:
        """As the processor writes grants: ``rewrite_permissions`` replaces the stored ones; so does a full sync's first
        write of a stored record, unless the record ``adds_permissions`` (some of its grants only); every other write
        adds."""
        refused = any(rec.external_record_id in self.fail_write_for for rec, _ in records_with_permissions)
        if self.fail_shared_with_me_writes:
            refused = refused or any(rec.shared_with_me_record_group_ids for rec, _ in records_with_permissions)
        if refused:
            raise RuntimeError(self.write_error_text)
        self.record_batches.append([rec for rec, _ in records_with_permissions])
        for record, permissions in records_with_permissions:
            stored_before = record.external_record_id in self.records
            first_full_sync_write = self.seen is not None and not self.seen.has("permissionsRewritten", record.id)
            replace = bool(record.rewrite_permissions) or (
                stored_before and first_full_sync_write and not record.adds_permissions
            )
            # As the processor links a record (``_process_record_body``, ``_link_record_to_group``): a write that names a
            # drive, or lists a "Shared with Me", takes it out of the drive its node names. Any other leaves that link, and
            # no later write that does not name that drive again sees it.
            external_id, names = record.external_record_id, record.external_record_group_id
            had = self.named.get(external_id) if stored_before else None
            now = names if names in self.record_groups else None
            if not stored_before or self.stays_in.get(external_id, ("", False))[0] == now:
                self.stays_in.pop(external_id, None)
            if had and not names and not record.shared_with_me_record_group_ids and external_id not in self.unlinked:
                self.stays_in[external_id] = (had, self._inherited(self.records[external_id]) == ("group", had))
            self.named[external_id] = now
            if self.inherit_at_write:
                self._fix_inheritance(record, self.records.get(record.external_record_id))
            if stored_before and "OWNED_BY" in (record.people_unknown or []):
                record.owners = self.records[record.external_record_id].owners   # its stored owner link stays
            self.records[record.external_record_id] = record
            self.unlinked.discard(record.external_record_id)
            self._note_seen("records", record.id)
            self._note_seen("permissionsRewritten", record.id)
            if await self.skips_permission_writes(record.connector_id):
                continue  # as the processor's: unlicensed, its grants and share links stay as stored
            links = self.shared_links.setdefault(record.external_record_id, set())
            links.update(g for g in record.shared_with_me_record_group_ids or [] if g in self.record_groups)
            if replace:
                self.permissions[record.external_record_id] = {}
            stored = self.permissions.setdefault(record.external_record_id, {})
            for p in permissions or []:
                if p.entity_type.value == "GROUP" and p.external_id not in self.user_groups:
                    continue
                stored[f"{p.entity_type.value}:{p.external_id}"] = p

    async def link_shared_records(self, connector_id: str, external_group_id: str, external_record_ids: Any) -> int:  # noqa: ANN401
        """As the processor does: each stored record not in the group yet, and whose own group it is not, joins it."""
        self._check("link_shared_records")
        if await self.skips_permission_writes(connector_id):
            return 0
        if external_group_id not in self.record_groups:
            return 0
        linked = 0
        for external_id in dict.fromkeys(external_record_ids):
            record = self.records.get(external_id)
            if record is None or external_id in self.unlinked or record.external_record_group_id == external_group_id:
                continue
            links = self.shared_links.setdefault(external_id, set())
            if external_group_id not in links:
                links.add(external_group_id)
                linked += 1
        return linked

    async def unlink_shared_records_except(
        self, connector_id: str, external_group_id: str, keep_external_ids: Any,  # noqa: ANN401
    ) -> int:
        """As the processor does: every record shared into the group leaves it, except those kept, one whose own group
        it is, and one it is the only group of."""
        self._check("unlink_shared_records_except")
        if external_group_id not in self.record_groups:
            return 0
        keep, left = set(keep_external_ids), 0
        for external_id, links in self.shared_links.items():
            record = self.records.get(external_id)
            if external_group_id not in links or external_id in keep or record is None:
                continue
            if record.external_record_group_id == external_group_id:
                continue
            if not record.external_record_group_id and links == {external_group_id}:
                continue
            links.discard(external_group_id)
            left += 1
        return left

    def _fix_inheritance(self, record: Record, before: Record | None) -> None:
        """``inherit_at_write``: what the record inherits from, chosen as it is written. When it joins another stored
        group, or syncs into one after a placeholder stood in for it, its children in another stored group stop inheriting
        from it and take their own group (``_hand_children_back_to_their_groups``); a child already in the group it joins
        is not linked again."""
        self.inherits[record.external_record_id] = self._inherits_when_written(record)
        group = record.external_record_group_id or None
        if group not in self.record_groups or before is not None and (before.external_record_group_id or None) == group:
            return
        for child_id, child in self.records.items():
            if (
                child.parent_external_record_id == record.external_record_id
                and child.external_record_group_id in self.record_groups and child.external_record_group_id != group
                and self.inherits.get(child_id) == ("parent", record.external_record_id)
            ):
                self.inherits[child_id] = ("group", child.external_record_group_id)

    async def on_new_record_groups(self, groups: list[tuple[Any, list[Any] | None]]) -> None:
        """``None`` for a group's grants keeps the stored ones, as the processor does; ``[]`` removes them."""
        self._check("on_new_record_groups")
        for group, permissions in groups:
            self.record_groups[group.external_group_id] = group
            if permissions is not None:
                self.record_group_permissions[group.external_group_id] = list(permissions)
            else:
                self.record_group_permissions.setdefault(group.external_group_id, [])
            self._note_seen("recordGroups", group.id)

    async def on_new_app_users(self, users: list[Any]) -> None:
        self._check("on_new_app_users")
        # As the processor's: unlicensed, no link is written.
        users = [u for u in users if not await self.skips_permission_writes(getattr(u, "connector_id", None))]
        for user in users:
            email = user.email.lower()
            stored = self.app_users.get(email)
            user_id = stored.id if stored else self.user_ids.get(email, user.id)
            self.app_users[email] = user.model_copy(update={"id": user_id})
            self.user_ids.setdefault(email, user_id)

    async def get_all_app_users(self, connector_id: str, *, raise_on_error: bool = False) -> list[Any]:
        if "get_all_app_users" in self.failing:
            if raise_on_error:
                raise RuntimeError("database unavailable (get_all_app_users)")
            return []                                                       # as the stores answer a soft read on a fault
        return list(self.app_users.values())

    async def get_app_creator_user(self, connector_id: str) -> Any:  # noqa: ANN401
        return self.creator

    async def get_user_by_source_id(
        self, source_user_id: str, connector_id: str, *, raise_on_error: bool = False,
    ) -> AppUser | None:
        if not raise_on_error and "get_user_by_source_id" in self.failing:
            return None                                                     # a soft read answers "not there" on a fault
        if "get_user_by_source_id" in self.answers_empty:
            return None                                                     # a lookup that comes back empty
        self._check("get_user_by_source_id")
        return next((u for u in self.app_users.values() if u.source_user_id == source_user_id), None)

    async def get_app_user_by_email(self, email: str, connector_id: str) -> AppUser | None:
        self._check("get_app_user_by_email")
        return self.app_users.get(email.lower())

    async def get_all_active_users(self, *, raise_on_error: bool = False) -> list[Any]:
        """The active PipesHub users. A failed read (``fail_active_users``) answers ``[]`` unless ``raise_on_error``, as the
        Neo4j and ArangoDB providers answer a failed ``get_users``."""
        if self.fail_active_users:
            if raise_on_error:
                raise RuntimeError("database unavailable")
            return []
        return [u for e, u in self.app_users.items() if e in self.active_emails]

    async def get_all_users(self, *, raise_on_error: bool = False) -> list[Any]:
        """Every user node of the org, active or not: the PipesHub users, and the inactive node each linked account outside
        PipesHub has. A failed read answers as ``get_all_active_users`` does."""
        if self.fail_active_users:
            if raise_on_error:
                raise RuntimeError("database unavailable")
            return []
        return [SimpleNamespace(email=e) for e in sorted(set(self.user_ids) | self.active_emails)]

    async def on_new_user_groups(self, groups: list[tuple[Any, list[Any]]]) -> None:
        if any(g.source_user_group_id in self.fail_group_write_for for g, _ in groups):
            raise RuntimeError("database unavailable (on_new_user_groups)")
        for group, members in groups:
            # As the processor: a stored group keeps its node id, and the full sync running sees it.
            held = self.user_groups.get(group.source_user_group_id)
            if held is not None:
                group.id = held.id
            self.user_groups[group.source_user_group_id] = group
            self.group_members[group.source_user_group_id] = sorted(m.email for m in members)
            self._note_seen("groups", group.id)

    def note_kept_user_groups(self, connector_id: str, groups: list[Any]) -> None:
        for group in groups:
            self._note_seen("groups", group.id)

    async def note_kept_user_group(self, connector_id: str, external_group_id: str) -> None:
        self._check("note_kept_user_group")
        held = self.user_groups.get(external_group_id)
        if held is not None:
            self._note_seen("groups", held.id)

    async def get_all_user_groups(self, connector_id: str, *, raise_on_error: bool = False) -> list[Any]:
        if not raise_on_error and "get_all_user_groups" in self.failing:
            return []                                                       # as the stores answer a soft read on a fault
        self._check("get_all_user_groups")
        return list(self.user_groups.values())

    async def on_user_group_deleted(self, external_group_id: str, connector_id: str) -> bool:
        # Like the real processor: a delete that fails raises.
        if external_group_id in self.fail_group_delete_for:
            raise RuntimeError("database unavailable (on_user_group_deleted)")
        self.deleted_groups.append(external_group_id)
        self.user_groups.pop(external_group_id, None)
        self.group_members.pop(external_group_id, None)
        return True

    async def get_user_group_by_external_id(
        self, connector_id: str, external_id: str, *, raise_on_error: bool = False,
    ) -> Any:  # noqa: ANN401
        if not raise_on_error and "get_user_group_by_external_id" in self.failing:
            return None                                                     # a soft read answers "not there" on a fault
        self._check("get_user_group_by_external_id")
        return self.user_groups.get(external_id)

    async def remove_principal_grant(
        self, connector_id: str, record_external_id: str, principal_type: str, principal_id: str,
    ) -> int:
        """As the processor's: the one edge the principal (by node id) holds on the record itself goes. Unlicensed, none."""
        self._check("remove_principal_grant")
        if await self.skips_permission_writes(connector_id):
            return 0
        self.removed_principals.append((record_external_id, principal_type, principal_id))
        stored = self.permissions.get(record_external_id, {})
        if principal_type == "USER":
            emails = {e for e, node in self.user_ids.items() if node == principal_id}
            doomed = [k for k, p in stored.items() if p.entity_type.value == "USER" and (p.email or "").lower() in emails]
        elif principal_type == "GROUP":
            groups = {g for g, group in self.user_groups.items() if group.id == principal_id}
            doomed = [k for k, p in stored.items() if p.entity_type.value == "GROUP" and p.external_id in groups]
        else:
            doomed = []
        for key in doomed:
            stored.pop(key)
        return len(doomed)

    async def remove_user_access_to_record(self, connector_id: str, external_id: str, user_id: str) -> None:
        self._check("remove_user_access_to_record")
        self.removed_access.append((external_id, user_id))
        user = next((u for u in self.app_users.values() if u.id == user_id), None)
        if user:
            stored = self.permissions.get(external_id, {})
            for key in [k for k, p in stored.items() if p.email == user.email]:
                stored.pop(key)

    async def on_record_deleted(self, record_id: str, **_: object) -> None:
        """As the processor's single-record delete: what survives under the record is pointed at the record's own
        parent (``_collect_orphans``, ``_reparent_orphans``)."""
        self._check("on_record_deleted")
        self.deleted_records.append(record_id)
        for external_id in [k for k, r in self.records.items() if r.id == record_id]:
            gone = self.records.pop(external_id)
            self.inherits.pop(external_id, None)
            for child_id, child in self.records.items():
                if child.parent_external_record_id == external_id:
                    child.parent_external_record_id = gone.parent_external_record_id
                    if self.inherits.get(child_id) == ("parent", external_id):
                        self.inherits[child_id] = self._inherits_when_written(child)

    async def on_records_deleted_cascade(self, record_ids: list[str], connector_id: str, **_: object) -> dict[str, Any]:
        self._check("on_records_deleted_cascade")
        failure = {"success": False, "reason": "database unavailable", "code": 500, "eventData": None}
        if self.cascade_mode == "fail":
            return failure
        doomed = {k for k, r in self.records.items() if r.id in record_ids}
        if self.cascade_mode == "partial":
            self.cascade_mode = None
            self.deleted_records.extend(self.records.pop(k).id for k in sorted(doomed))
            return failure
        grew = True
        while grew:
            children = {k for k, r in self.records.items() if r.parent_external_record_id in doomed} - doomed
            doomed |= children
            grew = bool(children)
        deleted = [self.records.pop(k).id for k in sorted(doomed)]
        self.deleted_records.extend(deleted)
        return {"success": True, "deleted_records": deleted, "failed_records": [], "successfully_deleted": len(deleted), "failed_count": 0}

    async def get_records_by_status(
        self, connector_id: str, status_filters: list[str] | None, limit: int | None = None, offset: int = 0,
        after_key: str | None = None, **_: object,
    ) -> list[Any]:
        rows = sorted((r for r in self.records.values()
                       if status_filters is None or getattr(r, "indexing_status", None) in status_filters),
                      key=lambda r: r.id)
        rows = [r for r in rows if after_key is None or r.id > after_key]
        return rows[:limit] if limit else rows

    async def reindex_existing_records(self, records: list[Any]) -> list[str]:
        self.reindexed.extend(records)
        return [r.id for r in records]


class FakeSyncPoints(dict):
    """The sync-point documents. ``clear()`` is a full sync's preparation (``delete_sync_points_by_connector_id``):
    it deletes every one except those stored with ``keepOnFullSync``. ``wipe()`` deletes them all, as deleting the
    connector does."""

    def clear(self) -> None:
        for key in [k for k, v in self.items() if not (isinstance(v, dict) and v.get("keepOnFullSync") is True)]:
            del self[key]

    def wipe(self) -> None:
        super().clear()


class FakeCheckpointStore:
    """In-memory sync-point collection behind ``DataStoreProvider.transaction()``.

    Writes merge into the stored document, as the Arango and Neo4j providers do.
    """

    def __init__(self) -> None:
        self.sync_points: dict[str, dict[str, Any]] = FakeSyncPoints()
        self.fail_reads = False
        # The connector's KV keys (``ConfigurationService``), which a full sync's prep does not delete.
        self.kv: dict[str, Any] = {}
        self.graph_provider = FakeAppNodes()

    async def get_sync_point(self, key: str, raise_on_error: bool = False) -> dict[str, Any] | None:
        if self.fail_reads:
            raise RuntimeError("checkpoint store unavailable")
        return self.sync_points.get(key)

    async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
        self.sync_points.setdefault(key, {}).update(storable(data))

    async def delete_sync_point(self, key: str) -> None:
        self.sync_points.pop(key, None)

    def cursor(self) -> dict[str, Any] | None:
        for key, value in self.sync_points.items():
            if key.endswith("/records/event_stream_cursor"):
                return value
        return None

    @asynccontextmanager
    async def transaction(self, explicit: bool | None = None) -> AsyncIterator["FakeCheckpointStore"]:
        yield self


class FakeAppNodes:
    """What the connector asks the graph provider itself: the app documents it writes (``pendingFullSync``), as
    ``update_node`` writes, and which records of ``db`` hang on anything (``keys_with_edges``)."""

    def __init__(self) -> None:
        self.apps: dict[str, dict[str, Any]] = {}
        self.db: FakeBoxRecordsDb | None = None
        # The number of records of each ask.
        self.asked_links: list[int] = []

    async def keys_with_edges(self, collection: str, keys: list[str], *, match: Any = ()) -> set[str]:  # noqa: ANN401
        """All but the records a full sync unlinked, when asked about a record's own links: the processor gives its place in
        the tree again to what it finds under a folder that changes drives, unlinked or not."""
        assert collection == "records" and {(spec.collection, spec.direction) for spec in match} == {
            ("belongsTo", "out"), ("inheritPermissions", "out"), ("entityRelations", "out"), ("permission", "in"),
        }
        self.asked_links.append(len(keys))
        gone = {self.db.records[i].id for i in self.db.unlinked if i in self.db.records} if self.db is not None else set()
        return set(keys) - gone

    async def update_node(self, key: str, collection: str, updates: dict[str, Any]) -> bool:
        assert collection == "apps", collection
        self.apps.setdefault(key, {}).update(updates)
        return True


class VirtualClock:
    """The governor's clock in these tests: a wait moves time on at once, so pacing, pauses and backoffs cost no real
    time and still come in order."""

    def __init__(self) -> None:
        self.now = 0.0
        self.started = datetime.now(timezone.utc)

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)
        await asyncio.sleep(0)

    def utc_now(self) -> datetime:
        return self.started + timedelta(seconds=self.now)


class FakeConfigService:
    """Serves one connector's etcd config document (CCG auth + filters), and keeps what a connector stores.

    The app's own service-account id is kept in ``values``, the governor's call counts and notices in ``budget``,
    and every other KV key in ``kv``, so a test about the connector's other keys sees only those.
    """

    def __init__(self, connector_id: str, config: dict[str, Any], kv: dict[str, Any] | None = None,
                 budget: dict[str, Any] | None = None) -> None:
        self.connector_id = connector_id
        self.config = config
        self.values: dict[str, Any] = {}
        self.kv = kv if kv is not None else {}
        self.budget = budget if budget is not None else {}
        self.fail_kv = False

    def _store_of(self, path: str) -> dict[str, Any]:
        if path.endswith("/box_service_account"):
            return self.values
        if f"/{self.connector_id}/box/budget" in path:
            return self.budget
        return self.kv

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        if self.fail_kv:
            raise RuntimeError("kv store unavailable")
        return [key for key in self._store_of(directory) if key.startswith(directory)]

    async def create_config_if_absent(self, path: str, value: object, **_: object) -> bool:
        if self.fail_kv:
            raise RuntimeError("kv store unavailable")
        store = self._store_of(path)
        if path in store:
            return False
        store[path] = copy.deepcopy(value)
        return True

    async def get_config(self, path: str, default: object = None, **_: object) -> object:
        if path == f"/services/connectors/{self.connector_id}/config":
            return self.config
        if self.fail_kv:
            raise RuntimeError("kv store unavailable")
        return self._store_of(path).get(path, default)

    async def set_config(self, path: str, value: object, **_: object) -> bool:
        """A copy is kept, as a real store keeps the bytes it was sent."""
        if self.fail_kv:
            return False
        self._store_of(path)[path] = copy.deepcopy(value)
        return True

    async def delete_config(self, path: str, **_: object) -> bool:
        if self.fail_kv:
            raise RuntimeError("kv store unavailable")
        return self._store_of(path).pop(path, None) is not None


bridge_cas_class(FakeConfigService)


CONNECTOR_ID = "box-1"


def ccg_config(**filters: object) -> dict[str, Any]:
    config: dict[str, Any] = {"auth": {"clientId": "cid", "clientSecret": "csecret", "enterpriseId": "ent-1"}}
    if filters:
        config["filters"] = filters
    return config


async def ready_connector(
    db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, config: dict[str, Any] | None = None, *,
    config_service: FakeConfigService | None = None,
) -> BoxConnector:
    """A connector that has run init(). Pass one ``config_service`` to several to share what they store, as runs do."""
    from app.connectors.sources.box.connector import BoxConnector

    connector = BoxConnector(
        logging.getLogger("test.box"), db, checkpoints,
        config_service or FakeConfigService(CONNECTOR_ID, config or ccg_config(), checkpoints.kv), CONNECTOR_ID, "team",
        "creator-1",
    )
    checkpoints.graph_provider.db = db
    assert await connector.init() is True
    return connector


async def run_refused(connector: BoxConnector, run: Callable[[], Awaitable[None]] | None = None) -> None:
    """A run in which Box refused the app's sign-in: it ends failed, and its one reconnect notice is sent."""
    with pytest.raises(ReconnectRequiredError, match="Box Admin Console"):
        await (run or connector.run_sync)()


async def run_failed(connector: BoxConnector, run: Callable[[], Awaitable[None]] | None = None) -> str:
    """A run in which Box refused the app what no sync can do without: it ends failed once the rest is done. The owner's
    notice text."""
    with pytest.raises(SyncIncompleteError):
        await (run or connector.run_sync)()
    return "\n".join(connector.run_state.problems)


@contextmanager
def run_counts() -> Iterator[SyncRunStats]:
    """What the run inside counts for its end, bound around it as the platform does: parts unread end it ``partial``."""
    stats = SyncRunStats()
    token = bind_run_stats(stats)
    try:
        yield stats
    finally:
        reset_run_stats(token)


@contextmanager
def ends_partial(connector: BoxConnector, partial: bool) -> Iterator[None]:
    """Around a run, which may not fail: it could not read, or keep, something it needed (``partial``), or nothing."""
    yield
    assert bool(connector._run_failures) is partial, connector._run_failures


async def run_incomplete(connector: BoxConnector, run: Callable[[], Awaitable[None]] | None = None) -> str:
    """A run that could not read, or keep, what it needed: it ends partial once the rest is done. The owner's notice text."""
    with ends_partial(connector, partial=True), run_counts() as counts:
        await (run or connector.run_sync)()
    assert counts.parts_unread or run, "the run ended as one that read everything"
    return "\n".join(connector.run_state.problems)


async def run_may_fail(run: Awaitable[None]) -> bool:
    """A run a staged fault may cut short on purpose (a generated world): whether it ended as a success. Only the run's own
    report of a refused or failed read is allowed; any other error still fails the test."""
    with run_counts() as counts:
        try:
            await run
        except (SyncIncompleteError, ReconnectRequiredError):
            return False
    return not counts.parts_unread
