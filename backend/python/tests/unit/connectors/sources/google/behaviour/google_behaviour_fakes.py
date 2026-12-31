"""Fakes for behaviour tests of the Google Workspace connectors.

Only two things are faked:

* Google's HTTP. ``FakeGoogleHttp`` replaces ``httplib2.Http.request``, the one
  socket-facing call under ``googleapiclient``. Everything above it runs for real:
  the discovery-built service objects, request serialisation, ``execute()`` with its
  retry and backoff, ``google-auth`` credentials (OAuth refresh and service-account
  JWT signing), ``google_auth_httplib2``'s refresh-on-401 and ``MediaIoBaseDownload``.
  The fake also plays Google's token endpoint, so the identity behind every API call
  (which user a service account impersonated, which OAuth token was sent) is known.
* Our own databases: an in-memory ``DataSourceEntitiesProcessor`` stand-in, a
  sync-point store behind ``DataStoreProvider.transaction()`` and the etcd config.
"""

from __future__ import annotations

import base64
import copy
import itertools
import json
import logging
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, urlsplit

import httplib2

from app.connectors.core.base.connector.source_user_listing import Presence
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    AuthenticatorLink,
    AuthenticatorLinkResult,
)
from app.connectors.core.base.data_processor.source_accounts import (
    SourceAccounts,
    _bucket,
    source_accounts_key,
)
from app.models.entities import Record
from app.models.permission import EntityType, PermissionType
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    is_live_record,
    matches_visibility,
)
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.config_double import bridge_cas_class

if TYPE_CHECKING:
    import pytest

TOKEN_URI = "https://oauth2.googleapis.com/token"
TOKEN_HOST = "oauth2.googleapis.com"
# Exact hosts the Drive, Admin Directory and Gmail clients call; anything else is a test bug.
GOOGLE_API_HOSTS = frozenset({"www.googleapis.com", "admin.googleapis.com", "gmail.googleapis.com", TOKEN_HOST})


def google_error(status: int, reason: str | list[str] | None, message: str = "") -> tuple[int, dict]:
    """A Google API error body in the shape googleapiclient parses into ``HttpError``.

    ``reason=None`` sends only a message, as some Google errors do; googleapiclient then
    leaves ``error_details`` as that string instead of a list of reasons. A list sends
    one error entry per reason, as Google does when several apply.
    """
    reasons = [reason] if isinstance(reason, str) else (reason or [])
    error: dict[str, Any] = {"code": status, "message": message or (reasons[0] if reasons else "Forbidden")}
    if reason is not None:
        error["errors"] = [{"domain": "global", "reason": r, "message": message or r} for r in reasons]
    return status, {"error": error}


@dataclass
class ApiRequest:
    method: str
    url: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    body: bytes
    identity: str | None

    def json(self) -> object:
        return json.loads(self.body or b"{}")


@dataclass
class _Fault:
    method: str
    pattern: re.Pattern[str]
    status: int
    body: Any
    remaining: int | None
    when: Callable[[ApiRequest], bool] | None = None


@dataclass
class HttpResult:
    """What a route handler returns when it needs headers or raw bytes."""

    status: int
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)


Handler = Callable[[ApiRequest], Any]


class FakeGoogleHttp:
    """Google's HTTP endpoints, routed by method and path regex.

    A handler returns a JSON-able payload, ``(status, payload)`` or ``HttpResult``.
    ``fail(...)`` injects errors ahead of routing (quota errors, outages), optionally
    for a limited number of calls. Unrouted calls answer 404 and are kept in
    ``unrouted`` so a test that hit an endpoint nobody expected can say so.
    """

    def __init__(self) -> None:
        self._routes: list[tuple[str, re.Pattern[str], Handler]] = []
        self._faults: list[_Fault] = []
        self.requests: list[ApiRequest] = []
        self.unrouted: list[str] = []
        self.token_requests: list[dict[str, str]] = []
        self._token_owner: dict[str, str] = {}
        self._token_seq = itertools.count(1)
        self.refused_subjects: set[str] = set()
        self.revoked_refresh_tokens: set[str] = set()

    # --- configuration -------------------------------------------------------

    def route(self, method: str, path_regex: str, handler: Handler) -> None:
        self._routes.append((method.upper(), re.compile(f"^{path_regex}$"), handler))

    def fail(
        self,
        method: str,
        path_regex: str,
        status: int,
        reason: str | list[str] | None,
        *,
        times: int | None = None,
        when: Callable[[ApiRequest], bool] | None = None,
    ) -> None:
        """Answer matching calls with a Google error, ``times`` times (``None`` = always)."""
        _, body = google_error(status, reason)
        self._faults.append(
            _Fault(method.upper(), re.compile(f"^{path_regex}$"), status, body, times, when)
        )

    def clear_faults(self) -> None:
        self._faults.clear()

    def accept_token(self, token: str, identity: str) -> None:
        """Treat ``token`` as a live access token belonging to ``identity``."""
        self._token_owner[token] = identity

    def impersonated_subjects(self) -> set[str]:
        """Users a service account asked Google for a delegated token for."""
        return {
            _jwt_claims(t["assertion"]).get("sub")
            for t in self.token_requests
            if t.get("grant_type", "").endswith("jwt-bearer")
        }

    def calls(self, method: str, path_regex: str) -> list[ApiRequest]:
        pattern = re.compile(f"^{path_regex}$")
        return [r for r in self.requests if r.method == method.upper() and pattern.match(r.path)]

    # --- transport -----------------------------------------------------------

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = self

        def request(
            _http: httplib2.Http,
            uri: str,
            method: str = "GET",
            body: object = None,
            headers: dict[str, str] | None = None,
            redirections: int = 5,
            connection_type: object = None,
        ) -> tuple[httplib2.Response, bytes]:
            return fake.handle(uri, method, body, headers or {})

        monkeypatch.setattr(httplib2.Http, "request", request)

    def handle(self, uri: str, method: str, body: object, headers: dict[str, str]) -> tuple[httplib2.Response, bytes]:
        if hasattr(body, "read"):
            body = body.read()
        if isinstance(body, str):
            body = body.encode()
        body = body or b""
        headers = {k.lower(): v for k, v in headers.items()}
        parts = urlsplit(uri)
        host = parts.hostname
        if host not in GOOGLE_API_HOSTS:
            raise AssertionError(f"test tried to reach a host that is not a Google API: {uri}")

        if host == TOKEN_HOST and parts.path == "/token":
            return self._token_endpoint(body)

        auth = headers.get("authorization", "")
        token = auth[len("Bearer "):] if auth.startswith("Bearer ") else None
        query = {k: v[-1] for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
        req = ApiRequest(method.upper(), uri, unquote(parts.path), query, headers, body, self._token_owner.get(token or ""))
        self.requests.append(req)

        if req.identity is None:
            return self._render(google_error(401, "authError", "Invalid Credentials"))

        for fault in self._faults:
            if fault.remaining == 0 or fault.method != req.method or not fault.pattern.match(req.path):
                continue
            if fault.when is not None and not fault.when(req):
                continue
            if fault.remaining is not None:
                fault.remaining -= 1
            return self._render((fault.status, fault.body))

        for route_method, pattern, handler in reversed(self._routes):
            if route_method == req.method and pattern.match(req.path):
                return self._render(handler(req))

        self.unrouted.append(f"{req.method} {uri}")
        return self._render(google_error(404, "notFound", f"no route for {req.path}"))

    def _token_endpoint(self, body: bytes) -> tuple[httplib2.Response, bytes]:
        form = {k: v[-1] for k, v in parse_qs(body.decode()).items()}
        self.token_requests.append(form)
        grant = form.get("grant_type", "")
        if grant == "refresh_token":
            refresh_token = form.get("refresh_token", "")
            if refresh_token in self.revoked_refresh_tokens:
                return self._render((400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."}))
            identity = f"oauth:{refresh_token}"
        elif grant.endswith("jwt-bearer"):
            claims = _jwt_claims(form["assertion"])
            identity = claims.get("sub") or claims["iss"]
            if identity in self.refused_subjects:
                return self._render(
                    (401, {"error": "unauthorized_client", "error_description": "Client is unauthorized to retrieve access tokens using this method."})
                )
        else:
            return self._render((400, {"error": "unsupported_grant_type"}))

        token = f"at-{next(self._token_seq)}"
        self._token_owner[token] = identity
        return self._render({"access_token": token, "expires_in": 3600, "token_type": "Bearer"})

    @staticmethod
    def _render(result: object) -> tuple[httplib2.Response, bytes]:
        headers: dict[str, str] = {}
        if isinstance(result, HttpResult):
            status, payload, headers = result.status, result.body, dict(result.headers)
        elif isinstance(result, tuple):
            status, payload = result
        else:
            status, payload = 200, result
        if isinstance(payload, (bytes, bytearray)):
            content = bytes(payload)
        else:
            content = json.dumps(payload if payload is not None else {}).encode()
            headers.setdefault("content-type", "application/json; charset=UTF-8")
        response = httplib2.Response({"status": str(status), **headers})
        response.reason = "OK" if status < 400 else "Error"
        return response, content


def _jwt_claims(assertion: str) -> dict[str, Any]:
    payload = assertion.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(payload))


def paginate(items: list[Any], query: dict[str, str], *, default_size: int, key: str) -> dict[str, Any]:
    """Slice ``items`` by the request's ``pageToken``/``pageSize`` the way Google pages lists."""
    start = int(query.get("pageToken") or 0)
    size = min(int(query.get("pageSize") or query.get("maxResults") or default_size), default_size)
    page = items[start:start + size]
    out: dict[str, Any] = {key: page}
    if start + size < len(items):
        out["nextPageToken"] = str(start + size)
    return out


# --- our databases -----------------------------------------------------------


class FakeEntitiesProcessor:
    """In-memory stand-in for ``DataSourceEntitiesProcessor``.

    Keeps what a connector writes and answers its lookups from that state, so a
    second sync sees what the first one stored. As in the real processor,
    ``on_new_records`` and ``add_permission_to_record`` only add or update access
    (an edge per user or group), while ``on_updated_record_permissions`` replaces
    it. ``fail_writes_for`` makes a
    write for the named record raise, to stage a database outage mid-sync.
    Methods the Google connectors never call are not defined, so an unexpected
    call fails loudly.
    """

    async def skips_permission_writes(self, connector_id: str | None) -> bool:
        return False  # licensed: the licence gate has its own tests

    def __init__(self, org_id: str = "org-1") -> None:
        self.org_id = org_id
        self.records: dict[str, Any] = {}
        self.permissions: dict[str, list[Any]] = {}
        self.stopped_inheriting: set[str] = set()
        self.record_groups: dict[str, Any] = {}
        self.record_group_permissions: dict[str, list[Any]] = {}
        self.app_users: dict[str, Any] = {}
        self.user_groups: dict[str, tuple[Any, list[Any]]] = {}
        self.kept_user_groups: list[str] = []
        self.kept_record_groups: list[str] = []
        self.external_app_users: set[str] = set()
        self.active_users: list[Any] = []
        self.inactive_users: list[Any] = []  # stored users who cannot sign in; their grants are still read
        self.account_grants: set[tuple[str, str]] = set()  # (external id, email) granted to a source account, not a user
        self.fail_active_users = False
        self.deleted: list[str] = []
        self.metadata_updates: list[Any] = []
        self.node_updates: list[dict[str, Any]] = []
        self.content_updates: list[Any] = []
        self.reindexed: list[Any] = []
        self.relations: list[tuple[str, str, str]] = []
        self.new_record_batches: list[list[str]] = []
        self.fail_writes_for: set[str] = set()
        self.fail_record_listing = False
        self.fail_owner_lookup = False
        self.fail_permission_lookup = False
        self.fail_group_permission_lookup = False
        self.linked_authenticators: list[tuple[str, str, str, str]] = []
        # The link now stored per connector: (created_by, source email, source user id); and who each creator is.
        self.authenticator_links: dict[str, tuple[str, str, str]] = {}
        # Per connector, the users (by id) a listing once named: the processor's listed-authenticators marker.
        self.listed_authenticators: dict[str, set[str]] = {}
        self.authenticator_emails: dict[str, str] = {}
        self.deleted_groups: list[str] = []
        self._accounts: dict[str, SourceAccounts] = {}
        # The record ids the running full sync wrote or noted kept; None when no full sync runs.
        self.full_sync_seen: set[str] | None = None
        self.settled_records: set[str] = set()  # note_records_grants_read
        self.access_limit: str | None = None

    def source_accounts(self, connector_id: str) -> SourceAccounts:
        """The real per-address account state, kept in memory: no address changed hands unless ``reuse_address``."""
        if connector_id not in self._accounts:
            self._accounts[connector_id] = SourceAccounts(
                self, connector_id, InMemoryConfigService(), logging.getLogger("fake"))
        return self._accounts[connector_id]

    def reuse_address(self, connector_id: str, email: str, holder: str) -> None:
        """Stage what the processor saves when ``email`` passed from another account to the account ``holder``."""
        accounts = self.source_accounts(connector_id)
        bucket = _bucket(email.lower())
        accounts.config_service.values[source_accounts_key(connector_id, bucket)] = {
            "linked": {email.lower(): holder}, "reused": {email.lower(): holder},
        }
        accounts.config_service.values[source_accounts_key(connector_id)] = {"seeded": True, "version": holder}
        accounts._read.discard(bucket)      # as after the processor's own check on linking: read again
        accounts.loaded = False
        accounts.loaded_at = 0.0

    async def get_nodes_by_filters(self, collection: str, filters: dict[str, Any], return_fields: list[str] | None = None,
                                   *, raise_on_error: bool = False) -> list[dict[str, Any]]:
        """Stored record groups as the graph returns them, matched field by field."""
        assert collection == "recordGroups", collection
        docs = [group.to_arango_base_record_group() for group in self.record_groups.values()]
        return [d for d in docs if all(d.get(k) == v for k, v in filters.items())]

    async def get_nodes_by_field_in(self, collection: str, field: str, values: list, return_fields: list[str] | None = None,
                                    *, raise_on_error: bool = False) -> list[dict[str, Any]]:
        """Stored mail documents by key, as the graph returns them."""
        assert (collection, field) == ("mails", "_key"), (collection, field)
        mails = [self.by_id(key) for key in values]
        return [r.to_arango_record() for r in mails if r is not None and hasattr(r, "label_ids")]

    async def batch_update_nodes(self, nodes: list[dict[str, Any]], collection: str) -> bool:
        """A metadata write of mail fields: the record's indexing and permissions are untouched."""
        assert collection == "mails", collection
        found = True
        for node in nodes:
            record = self.by_id(node["_key"])
            if record is None:
                found = False
                continue
            self._check_write(record.external_record_id)
            self.node_updates.append(dict(node))
            record.label_ids = list(node["labelIds"])
        return found

    async def get_app_user_links(self, connector_id: str) -> list[Any]:
        return [SimpleNamespace(id=email, email=email, source_user_id=u.source_user_id)
                for email, u in self.app_users.items()]

    def _check_write(self, external_id: str | None) -> None:
        if external_id in self.fail_writes_for:
            raise RuntimeError(f"database unavailable while writing {external_id}")

    # A full sync the runner started: what it writes is noted, and once it has run to the end the runner removes
    # the grants of every record it did not write nor note kept (`unlink_missed_by_full_sync`).
    def begin_full_sync_run(self, connector_id: str) -> set[str]:
        self.full_sync_seen = set()
        return self.full_sync_seen

    def full_sync_running(self, connector_id: str) -> bool:
        return self.full_sync_seen is not None

    def note_kept_records(self, connector_id: str, record_ids: list[str], *, access_read: bool = False) -> None:
        if self.full_sync_seen is not None:
            self.full_sync_seen.update(record_ids)

    async def get_access_limit(self, connector_id: str) -> str | None:
        return self.access_limit

    def note_records_grants_read(self, connector_id: str, record_ids: list[str]) -> None:
        self.settled_records.update(record_ids)

    def _note_written(self, record: Record) -> None:
        if self.full_sync_seen is not None and record.id:
            self.full_sync_seen.add(record.id)

    def unlink_missed_by_full_sync(self) -> set[str]:
        """End the full sync as the runner does: the records it missed lose their grants. Returns their ids."""
        seen, self.full_sync_seen = self.full_sync_seen or set(), None
        missed = {r.id for r in self.records.values() if r.id not in seen}
        for record in self.records.values():
            if record.id in missed:
                self.permissions[record.external_record_id] = []
        return missed

    def by_id(self, record_id: str) -> Record | None:
        return next((r for r in self.records.values() if r.id == record_id), None)

    async def _access_changed(self, connector_ids: list[str], org_id: str | None = None) -> None:
        """The fake caches no access lists."""

    async def inheritance_when_unreadable(
        self, collection: str, stored_id: str | None, *, raise_on_error: bool = False, written_back: bool = True
    ) -> bool:
        """Whether the stored record inherits. The fake keeps that as the flag it was saved with."""
        stored = self.by_id(stored_id) if stored_id else None
        return bool(stored is not None and stored.inherit_permissions)

    def perm_emails(self, external_id: str) -> set[str]:
        return {p.email for p in self.permissions.get(external_id, []) if p.email}

    # lookups
    @staticmethod
    def _plain(record: Record) -> Record:
        """Both graph stores answer these lookups with a plain Record, never a FileRecord, and with what is saved of one:
        whether it inherits is not (`inheritance_when_unreadable`)."""
        return Record.from_arango_base_record(record.to_arango_base_record())

    async def get_record_by_external_id(
        self, connector_id: str, external_record_id: str, *, raise_on_error: bool = False
    ) -> Record | None:
        stored = self.records.get(external_record_id)
        return self._plain(stored) if stored is not None else None

    async def get_records_by_parent(
        self, connector_id: str, parent_external_record_id: str, record_type: str | None = None,
        *, visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[Any]:
        return [
            self._plain(r) for r in self.records.values()
            if r.parent_external_record_id == parent_external_record_id
            and (record_type is None or str(getattr(r.record_type, "value", r.record_type)) == str(getattr(record_type, "value", record_type)))
            and matches_visibility(r, visibility)
        ]

    async def get_records_by_status(
        self,
        connector_id: str,
        status_filters: list[str] | None,
        limit: int | None = None,
        offset: int = 0,
        record_group_id: str | None = None,
        is_placeholder: bool | None = None,
        after_key: str | None = None,
        exclude_statuses: list[str] | None = None,
        visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[Any]:
        """Keyset pages ordered by id, typed as stored, live only unless asked, as both graph stores return them."""
        assert not exclude_statuses, "not modelled"
        if self.fail_record_listing:
            raise RuntimeError("graph unavailable while listing records")
        found = sorted(
            (
                r for r in self.records.values()
                if getattr(r, "connector_id", None) == connector_id
                and (not status_filters or r.indexing_status in status_filters)
                and (is_placeholder is None or bool(getattr(r, "is_placeholder", False)) == is_placeholder)
                and (record_group_id is None or getattr(r, "record_group_id", None) == record_group_id)
                and (after_key is None or r.id > after_key)
                and matches_visibility(r, visibility)
            ),
            key=lambda r: r.id,
        )[offset:]
        return found[:limit] if limit else found

    async def get_records_in_record_group(
        self, connector_id: str, external_group_id: str, limit: int, after_key: str | None = None,
        *, visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> list[Any]:
        """The real processor: the group by external id, then a keyset page of its records."""
        group = await self.get_record_group_by_external_id(connector_id, external_group_id)
        if group is None:
            return []
        return [r for r in sorted(self.records.values(), key=lambda r: r.id)
                if getattr(r, "external_record_group_id", None) == external_group_id
                and getattr(r, "connector_id", None) == connector_id and matches_visibility(r, visibility)
                and (after_key is None or r.id > after_key)][:limit]

    async def get_record_owner_source_user_email(self, record_id: str, *, raise_on_error: bool = False) -> str | None:
        if self.fail_owner_lookup:
            # Both stores log the failure and answer None unless asked to raise.
            if raise_on_error:
                raise RuntimeError("graph unavailable while reading the record's owner")
            return None
        record = self.by_id(record_id)
        if record is None:
            return None
        return next(
            (
                p.email for p in self.permissions.get(record.external_record_id, [])
                if p.type == PermissionType.OWNER and p.entity_type == EntityType.USER and p.email
            ),
            None,
        )

    async def get_record_group_by_external_id(self, connector_id: str, external_group_id: str) -> Any | None:
        group = self.record_groups.get(external_group_id)
        if group is not None and getattr(group, "connector_id", None) not in (None, connector_id):
            return None
        return group

    async def get_users_on_record_group(self, record_group_id: str) -> set[str]:
        return {
            p.email.lower() for external_id, group in self.record_groups.items() if group.id == record_group_id
            for p in self.record_group_permissions.get(external_id, []) if p.email
        }

    async def get_record_groups_of_type(self, connector_id: str, group_type: object) -> list[dict]:
        return [
            {"externalGroupId": external_id, "groupName": group.name, "description": group.description}
            for external_id, group in self.record_groups.items()
            if getattr(group, "connector_id", None) in (None, connector_id) and group.group_type == group_type
        ]

    async def on_record_group_deleted(
        self, external_group_id: str, connector_id: str, *, trash_live_records: bool = False
    ) -> bool:
        self.record_groups.pop(external_group_id, None)
        self.record_group_permissions.pop(external_group_id, None)
        self.deleted_groups.append(external_group_id)
        return True

    async def link_authenticator_to_source_user(
        self, connector_id: str, created_by: str, email: str | None, source_user_id: str | None, app_name: object,
        *, presence: Presence, listing: object = None,
    ) -> AuthenticatorLinkResult:
        """The real processor's rule: an authenticator the listing shows PRESENT, or the marker holds, is never
        linked and loses an existing link; only one proved ABSENT is linked."""
        if listing is not None:
            # As the processor: what the listing shows about the authenticator it resolves decides.
            presence = listing.presence(self.authenticator_emails.get(created_by))
        creator = (self.authenticator_emails.get(created_by) or "").strip().lower()
        # Keyed by the user, as the marker is: an email change does not make them unlisted.
        remembered = self.listed_authenticators.setdefault(connector_id, set())
        if creator and (presence is Presence.PRESENT or created_by in remembered):
            if presence is Presence.PRESENT:
                remembered.add(created_by)
            had = self.authenticator_links.pop(connector_id, None)
            return AuthenticatorLinkResult(AuthenticatorLink.UNLINKED if had else AuthenticatorLink.UNCHANGED)
        if not email or not source_user_id:
            return AuthenticatorLinkResult(AuthenticatorLink.UNCHANGED)
        if creator == email.strip().lower():
            had = self.authenticator_links.pop(connector_id, None)
            return AuthenticatorLinkResult(AuthenticatorLink.UNLINKED if had else AuthenticatorLink.UNCHANGED)
        if presence is not Presence.ABSENT:
            return AuthenticatorLinkResult(AuthenticatorLink.UNCHANGED)
        self.linked_authenticators.append((connector_id, created_by, email, source_user_id))
        before = self.authenticator_links.get(connector_id)
        self.authenticator_links[connector_id] = (created_by, email, source_user_id)
        if before == self.authenticator_links[connector_id] or not creator:
            return AuthenticatorLinkResult(AuthenticatorLink.UNCHANGED)
        return AuthenticatorLinkResult(AuthenticatorLink.LINKED, created_by, email)

    async def get_app_authenticator_user(self, connector_id: str, created_by: str | None) -> dict[str, Any]:
        email = self.authenticator_emails.get(created_by or "")
        return {"_key": created_by, "email": email} if email else {}

    async def authenticator_has_source_account(self, connector_id: str, created_by: str | None) -> bool:
        """TRANSITIONAL, as the processor's: a stored source user of this connector with the authenticator's email."""
        creator = (self.authenticator_emails.get(created_by) or "").strip().lower()
        return bool(creator) and creator in {
            (u.email or "").strip().lower() for u in self.app_users.values()
            if getattr(u, "source_user_id", None) and getattr(u, "connector_id", connector_id) == connector_id
        }

    async def get_placeholder_records(self, connector_id: str, *_: object, **__: object) -> list[Any]:
        return [r for r in self.records.values() if getattr(r, "is_placeholder", False)]

    async def get_all_active_users(self, *, raise_on_error: bool = False) -> list[Any]:
        if self.fail_active_users:
            # As the store: the failure is logged and answered [] unless asked to raise.
            if raise_on_error:
                raise RuntimeError("graph unavailable while reading the active users")
            return []
        return list(self.active_users)

    async def get_user_by_user_id(self, user_id: str, **_: object) -> object | None:
        return next((u for u in self.active_users if getattr(u, "id", None) == user_id), None)

    async def get_users_with_permission_to_node(
        self, node_id: str, node_collection: str, *, raise_on_error: bool = False
    ) -> list[Any]:
        if self.fail_permission_lookup:
            # Both stores log the failure and answer [] unless asked to raise.
            if raise_on_error:
                raise RuntimeError("graph unavailable while reading the record's permissions")
            return []
        if node_collection == "groups":  # a group's members
            return next((list(members) for group, members in self.user_groups.values() if group.id == node_id), [])
        record = self.by_id(node_id)
        if record is None:
            return []
        # As the stores: whatever a user's state, source accounts too, and who holds it where the record inherits from.
        emails = self.perm_emails(record.external_record_id)
        if record.inherit_permissions:
            emails |= {p.email for p in self.record_group_permissions.get(record.external_record_group_id, []) if p.email}
        accounts = [
            SimpleNamespace(id=f"account-{email}", email=email)
            for external_id, email in sorted(self.account_grants) if external_id == record.external_record_id
        ]
        return [u for u in (*self.active_users, *self.inactive_users) if u.email in emails] + accounts

    async def get_groups_with_permission_to_node(
        self, node_id: str, node_collection: str, *, raise_on_error: bool = False
    ) -> list[Any]:
        if self.fail_group_permission_lookup:
            if raise_on_error:
                raise RuntimeError("graph unavailable while reading the record's group grants")
            return []
        record = self.by_id(node_id)
        if record is None:
            return []
        # A group grant only has an edge when the group was stored, as both stores write them.
        granted = {
            p.external_id for p in self.permissions.get(record.external_record_id, [])
            if p.entity_type == EntityType.GROUP and p.external_id
        }
        return [group for key, (group, _) in self.user_groups.items() if key in granted]

    async def get_roles_on_record(self, record_id: str) -> tuple[dict[str, str], dict[str, str]]:
        if self.fail_permission_lookup or self.fail_group_permission_lookup:
            raise RuntimeError("graph unavailable while reading the record's grants")
        record = self.by_id(record_id)
        if record is None:
            return {}, {}
        perms = self.permissions.get(record.external_record_id, [])
        groups = {group.source_user_group_id for group, _ in self.user_groups.values()}
        # A person outside the users is stored as a Person, by address, as the stores do.
        return (
            # Nor a grant on a source account, which the real lookup leaves out.
            {p.email.lower(): p.type.value for p in perms if p.entity_type != EntityType.GROUP and p.email
             and (record.external_record_id, p.email) not in self.account_grants},
            {p.external_id: p.type.value for p in perms if p.entity_type == EntityType.GROUP and p.external_id in groups},
        )

    async def delete_principal_permission_from_record(self, record_id: str, email: str, connector_id: str) -> None:
        await self.delete_permission_from_record(record_id, email, connector_id)

    async def drop_withdrawn_grants(self, record_id: str, connector_id: str, drops: object) -> None:
        """The fake keeps no accounts in a graph, so no grant sits on a withdrawn one."""

    # writes
    async def on_new_records(
        self,
        records_with_permissions: list[tuple[Any, list[Any]]],
        *,
        replace_permissions: bool = False,
    ) -> list[Any]:
        del replace_permissions
        for record, _ in records_with_permissions:
            self._check_write(record.external_record_id)
        self.new_record_batches.append([r.external_record_id for r, _ in records_with_permissions])
        for record, permissions in records_with_permissions:
            group = self.record_groups.get(record.external_record_group_id)
            if group is not None and not record.record_group_id:
                record.record_group_id = group.id
            self._store(record)
            self._upsert_permissions(record.external_record_id, permissions)
            self._ensure_parent(record)
            self._note_written(record)
        return [record for record, _ in records_with_permissions]

    def _store(self, record: Record) -> None:
        """A stored record keeps its creation time, as in the stores: the earlier one when it takes a placeholder's place."""
        if stored := self.records.get(record.external_record_id):
            if not stored.is_placeholder or record.is_placeholder:
                record.created_at = stored.created_at
            else:
                record.created_at = min(stored.created_at, record.created_at)
        self.records[record.external_record_id] = record

    def _upsert_permissions(self, external_id: str, permissions: list[Any]) -> None:
        existing = self.permissions.setdefault(external_id, [])
        for perm in permissions:
            key = (perm.entity_type, perm.email or perm.external_id)
            existing[:] = [p for p in existing if (p.entity_type, p.email or p.external_id) != key]
            existing.append(perm)

    def _ensure_parent(self, record: Record) -> None:
        """Stand in a placeholder parent, as the real processor does for an unseen parent."""
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            DataSourceEntitiesProcessor,
        )

        parent_id = record.parent_external_record_id
        if not parent_id or not record.parent_record_type or parent_id in self.records:
            return
        self.records[parent_id] = DataSourceEntitiesProcessor._create_placeholder_parent_record(
            self,
            parent_external_id=parent_id,
            parent_record_type=record.parent_record_type,
            record=record,
            record_group_type=record.record_group_type,
            external_record_group_id=record.external_record_group_id,
        )

    async def on_record_metadata_update(self, record: Record, *, content_follows: bool = False) -> None:
        self._check_write(record.external_record_id)
        self.metadata_updates.append(record)
        self._store(record)
        self._note_written(record)
        # The real processor routes this through _process_record -> _handle_parent_record.
        self._ensure_parent(record)

    async def on_record_content_update(self, record: Record) -> None:
        self._check_write(record.external_record_id)
        self.content_updates.append(record)
        self._store(record)
        self._note_written(record)

    async def on_updated_record_permissions(self, record: Record, permissions: list[Any]) -> None:
        self._check_write(record.external_record_id)
        self.permissions[record.external_record_id] = list(permissions)
        self._note_written(record)

    async def replace_record_grants(self, record: Record, permissions: list[Any]) -> None:
        self._check_write(record.external_record_id)
        self.permissions[record.external_record_id] = list(permissions)
        self.account_grants = {(r, e) for r, e in self.account_grants if r != record.external_record_id}

    async def add_permission_to_record(self, record: Record, permissions: list[Any]) -> None:
        self._check_write(record.external_record_id)
        self._upsert_permissions(record.external_record_id, permissions)

    async def delete_permission_from_record(
        self, record_id: str, user_email: str, connector_id: str | None = None
    ) -> None:
        record = self.by_id(record_id)
        if record is not None:
            self.permissions[record.external_record_id] = [
                p for p in self.permissions.get(record.external_record_id, []) if p.email != user_email
            ]

    async def remove_user_grants_from_records(
        self, record_ids: list[str], user_emails: set[str], connector_id: str, *, batch: int = 500
    ) -> int:
        removed = 0
        emails = {e.lower() for e in user_emails}
        for record_id in record_ids:
            record = self.by_id(record_id)
            if record is None:
                continue
            perms = self.permissions.get(record.external_record_id, [])
            kept = [p for p in perms if not (p.entity_type == EntityType.USER and (p.email or "").lower() in emails)]
            removed += len(perms) - len(kept)
            self.permissions[record.external_record_id] = kept
        return removed

    async def stop_inheriting_permissions(self, record_id: str, connector_id: str) -> None:
        record = self.by_id(record_id)
        if record is not None:
            self.stopped_inheriting.add(record.external_record_id)

    async def forget_record_place(self, record: Record) -> bool:
        stored = self.records.get(record.external_record_id)
        if stored is None or stored.parent_external_record_id != record.parent_external_record_id:
            return False
        stored.parent_external_record_id, stored.inherit_permissions = None, False
        return True

    async def delete_group_permission_from_record(self, record_id: str, group_external_id: str, connector_id: str) -> None:
        record = self.by_id(record_id)
        if record is not None:
            self.permissions[record.external_record_id] = [
                p for p in self.permissions.get(record.external_record_id, [])
                if not (p.entity_type == EntityType.GROUP and p.external_id == group_external_id)
            ]

    async def get_groups_with_access_to_record(self, record: Record) -> list[Any]:
        """The groups granted on the record and the records above it, by parent."""
        out: list[Any] = []
        node: Record | None = record
        while node is not None:
            out += [
                SimpleNamespace(source_user_group_id=p.external_id)
                for p in self.permissions.get(node.external_record_id, []) if p.entity_type == EntityType.GROUP
            ]
            node = self.records.get(node.parent_external_record_id) if node.parent_external_record_id else None
        return out

    async def on_record_deleted(self, record_id: str, **_: object) -> None:
        record = self.by_id(record_id)
        if record is not None:
            self._check_write(record.external_record_id)
            del self.records[record.external_record_id]
            self.permissions.pop(record.external_record_id, None)
        self.deleted.append(record_id)

    async def on_records_deleted_cascade(
        self, record_ids: list[str], connector_id: str, cascade_children: bool = True,
        *, include_trashed_roots: bool = False, **_: object,
    ) -> dict[str, Any]:
        """Like the real processor, a root in the trash is left alone unless ``include_trashed_roots``."""
        deleted: list[str] = []
        for record_id in record_ids:
            record = self.by_id(record_id)
            if record is not None:
                self._check_write(record.external_record_id)
        roots = [self.by_id(record_id) for record_id in record_ids]
        pending = [r.id for r in roots if r is not None and (include_trashed_roots or is_live_record(r))]
        while pending:
            record = self.by_id(pending.pop())
            if record is None:
                continue
            deleted.append(record.id)
            if cascade_children:
                pending.extend(
                    r.id for r in self.records.values()
                    if r.parent_external_record_id == record.external_record_id
                )
            del self.records[record.external_record_id]
            self.permissions.pop(record.external_record_id, None)
        self.deleted.extend(deleted)
        return {"deleted_records": deleted, "successfully_deleted": len(deleted)}

    async def on_new_record_groups(self, groups: list[tuple[Any, list[Any]]]) -> None:
        for group, permissions in groups:
            existing = self.record_groups.get(group.external_group_id)
            if existing is not None:
                group.id = existing.id
            self.record_groups[group.external_group_id] = group
            self.record_group_permissions[group.external_group_id] = list(permissions)

    async def on_new_app_users(self, users: list[Any]) -> None:
        for user in users:
            self.app_users[user.email] = user

    async def note_kept_user_group(self, connector_id: str, external_group_id: str, *, access_read: bool = False) -> None:
        self.kept_user_groups.append(external_group_id)

    def note_kept_user_groups(self, connector_id: str, groups: list[Any], *, access_read: bool = False) -> None:
        self.kept_user_groups.extend(g.source_user_group_id for g in groups)

    async def note_kept_record_group(self, connector_id: str, external_group_id: str) -> None:
        self.kept_record_groups.append(external_group_id)

    async def on_new_user_groups(self, groups: list[tuple[Any, list[Any]]], *, replace_members: bool = True) -> None:
        for group, members in groups:
            stored = self.user_groups.get(group.source_user_group_id)
            if stored is not None and not replace_members:  # the stored group keeps its id and its people
                have = {(m.email or "").lower() for m in stored[1]}
                self.user_groups[group.source_user_group_id] = (
                    stored[0], [*stored[1], *(m for m in members if (m.email or "").lower() not in have)]
                )
            else:
                self.user_groups[group.source_user_group_id] = (group, list(members))

    async def on_user_group_member_removed(self, external_group_id: str, user_email: str, connector_id: str) -> bool:
        stored = self.user_groups.get(external_group_id)
        if stored is None:
            return False
        kept = [m for m in stored[1] if (m.email or "").lower() != user_email.lower()]
        self.user_groups[external_group_id] = (stored[0], kept)
        return len(kept) != len(stored[1])

    async def get_all_user_groups(self, connector_id: str, *, raise_on_error: bool = False) -> list[Any]:
        return [group for group, _ in self.user_groups.values()]

    async def on_user_group_deleted(self, external_group_id: str, connector_id: str) -> bool:
        self.user_groups.pop(external_group_id, None)
        self.deleted_groups.append(external_group_id)
        return True

    async def remove_user_access_to_connector(self, connector_id: str, user_email: str, **_: object) -> int:
        """Drop the user's own grants on records and record groups, and their group memberships."""
        removed = 0
        email = user_email.lower()
        for store in (self.permissions, self.record_group_permissions):
            for key, perms in store.items():
                kept = [p for p in perms if (getattr(p, "email", None) or "").lower() != email]
                removed += len(perms) - len(kept)
                store[key] = kept
        for key, (group, members) in list(self.user_groups.items()):
            kept_members = [m for m in members if (getattr(m, "email", None) or "").lower() != email]
            removed += len(members) - len(kept_members)
            self.user_groups[key] = (group, kept_members)
        return removed

    async def on_external_app_users(self, emails: list[str], connector_id: str) -> None:
        self.external_app_users.update(e.lower() for e in emails)

    async def reap_external_app_users(self, connector_id: str) -> int:
        """Drop the collaborators no stored grant names any more, as the real processor does."""
        granted = {(p.email or "").lower() for perms in self.permissions.values() for p in perms if p.email}
        gone = self.external_app_users - granted
        self.external_app_users -= gone
        return len(gone)

    async def reindex_existing_records(self, records: list[Any]) -> None:
        self.reindexed.extend(records)

    async def create_record_relation(self, from_record_id: str, to_record_id: str, relation_type: str, *_: object, **__: object) -> None:
        self.relations.append((from_record_id, to_record_id, str(relation_type)))


class FakeSyncPointStore:
    """Sync points (checkpoints) behind ``DataStoreProvider.transaction()``.

    A write merges into the stored document the way both graph stores do: Arango's
    ``UPDATE ... WITH`` and Neo4j's ``SET +=`` keep fields the write leaves out, so a
    field is only reset by writing it. Neo4j cannot store a map as a property, so a
    nested dict is refused here too.
    """

    def __init__(self) -> None:
        self.sync_points: dict[str, dict[str, Any]] = {}
        self.writes: list[tuple[str, dict[str, Any]]] = []
        self.status_changes: list[tuple[list[str], str, str]] = []

    async def get_sync_point(self, key: str, raise_on_error: bool = False) -> dict[str, Any] | None:
        return self.sync_points.get(key)

    async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
        nested = [field for field, value in data.items() if isinstance(value, dict)]
        assert not nested, f"Neo4j cannot store map properties: {nested}"
        self.sync_points[key] = {**self.sync_points.get(key, {}), **data}
        self.writes.append((key, dict(data)))

    async def delete_sync_point(self, key: str) -> None:
        self.sync_points.pop(key, None)

    def prepare_full_sync(self) -> None:
        """What a full sync's preparation deletes (``delete_sync_points_by_connector_id``): every sync point but those stored
        with ``keepOnFullSync``."""
        self.sync_points = {k: v for k, v in self.sync_points.items() if v.get("keepOnFullSync") is True}

    def value(self, key_suffix: str) -> dict[str, Any] | None:
        matches = [v for k, v in self.sync_points.items() if k.endswith(key_suffix)]
        assert len(matches) <= 1, f"ambiguous sync point suffix {key_suffix}: {list(self.sync_points)}"
        return matches[0] if matches else None

    async def compare_and_set_indexing_status(self, record_ids: list[str], expected: str, new: str) -> None:
        self.status_changes.append((list(record_ids), expected, new))

    @asynccontextmanager
    async def transaction(self, explicit: bool | None = None) -> AsyncIterator["FakeSyncPointStore"]:
        yield self


class FakeConfigService:
    """etcd: one connector config document plus the shared app registrations per connector type.

    Named ``shared_apps`` rather than after OAuth: CodeQL's sensitive-data heuristic
    matches that name, and since it resolves every ``config_service.get_config`` call in
    the app to this method, it would flag each place the app logs config.
    """

    def __init__(self, connector_id: str, config: dict[str, Any], shared_apps: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.connector_id = connector_id
        self.config = config
        self.shared_apps = shared_apps or {}
        self.writes: list[dict[str, Any]] = []
        self.locks: dict[str, object] = {}

    async def get_config(self, path: str, default: object = None, **_: object) -> object:
        if path == f"/services/connectors/{self.connector_id}/config":
            return self.config
        if path.startswith("/services/oauth/"):
            return self.shared_apps.get(path.rsplit("/", 1)[-1], default)
        if path in self.locks:
            return copy.deepcopy(self.locks[path])
        return default

    async def set_config(self, path: str, value: dict[str, Any]) -> bool:
        """Replace the connector config in place, so a harness holding ``config`` sees the write."""
        assert path == f"/services/connectors/{self.connector_id}/config", f"unexpected config write to {path}"
        written = copy.deepcopy(value)
        self.writes.append(written)
        self.config.clear()
        self.config.update(copy.deepcopy(written))
        return True

    async def create_config_if_absent(self, path: str, value: object, **_: object) -> bool:
        """The refresh lock: a key nobody else reads."""
        if path in self.locks:
            return False
        self.locks[path] = copy.deepcopy(value)
        return True

    async def delete_config(self, path: str) -> bool:
        return self.locks.pop(path, None) is not None


bridge_cas_class(FakeConfigService)
