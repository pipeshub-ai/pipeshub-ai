"""The joint connector run's harness: a real connector against the connectors simulator, a real graph store, and the
record query as it ships.

Only the configuration store (in memory), the broker (a recorder) and notifications are stand-ins. Indexing is played
by streaming each record as the indexing service does (``streaming_for_indexing``) and writing back the virtual record
id and COMPLETED it would write. The text part of a question runs the engine's own text step (``run_text_step``) over
an index built from those streams (``StreamedText``), so the phrases are looked for in the text the connector served.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import re
import uuid
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp
import httpx
import requests

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.connector.stream_purpose import streaming_for_indexing
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.sync.sync_runner import (
    _begin_full_sync_run,
    _unlink_what_full_sync_missed,
)
from app.connectors.sources.web import address_guard
from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    get_entity_access_context,
)
from app.modules.retrieval.lexical_search import LexicalHit, LexicalSearchResult
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.model import RecordQuery, RecordQueryResult
from app.modules.retrieval.record_query.text_step import (
    Hits,
    Match,
    TextOutcome,
    run_text_step,
)
from app.services.graph_db.common.record_query_rows import has_searchable_text
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable, Iterable

    import pytest

SIM = os.environ.get("CONNSIM_URL", "").rstrip("/")
# How long one phase (a sync, the indexing pass) may take before the run shows where every task waits and fails.
# A stall inside the event loop never trips the test's timeout soon: the loop is idle, not blocked.
PHASE_S = 420
TS = 1_700_000_000_000
LOCAL = {"127.0.0.1", "localhost", "::1"}
_WORD = re.compile(r"\w+")


def sim_url(name: str) -> str:
    """The simulator's address when it serves ``name`` (rtest.sh exports ``<NAME>_SIM_URL``), else ''."""
    return os.environ.get(f"{name.upper()}_SIM_URL", "").rstrip("/") and SIM


def point_google_at(monkeypatch: pytest.MonkeyPatch, base: str) -> None:
    """Google clients reach the simulator. ``build`` takes its host from Google's bundled API description, so it is
    rebuilt here with that host swapped for the simulator's; the service account key is not read, and every call
    names the person it acts as in the bearer (``sim:<address>``), which is how the simulator knows them."""
    import httplib2
    from google.oauth2 import service_account
    from googleapiclient.discovery import build as real_build

    import app.sources.client.google.google as google_client

    def with_bearer(request: Callable[..., Any], subject: str) -> Callable[..., Any]:
        def send(uri: str, method: str = "GET", body: Any = None, headers: Any = None, *a: Any, **kw: Any) -> Any:  # noqa: ANN401
            return request(uri, method, body, {**(headers or {}), "authorization": f"Bearer sim:{subject}"}, *a, **kw)
        return send

    class SubjectHttp:
        """Shaped like google-auth's AuthorizedHttp (an inner ``http``), so the product's transport swap keeps it."""

        def __init__(self, subject: str) -> None:
            self.http, self.subject = httplib2.Http(timeout=60), subject

        def __getattr__(self, name: str) -> Any:  # noqa: ANN401
            return getattr(self.http, name)

        def request(self, uri: str, method: str = "GET", body: Any = None, headers: Any = None, **kw: Any) -> Any:  # noqa: ANN401
            return with_bearer(self.http.request, self.subject)(uri, method, body, headers, **kw)

    class Subject:
        def __init__(self, subject: str | None) -> None:
            self.subject = subject

    def credentials(cls: Any, info: Any, scopes: Any = None, subject: str | None = None, **kw: Any) -> Subject:  # noqa: ANN401
        return Subject(subject)

    def build(service: str, version: str, credentials: Any = None, **kw: Any) -> Any:  # noqa: ANN401
        from google.api_core.client_options import ClientOptions

        kw.pop("client_options", None)
        kw.pop("cache_discovery", None)
        endpoint = base.rstrip("/") + "/" + ("drive/v3/" if service == "drive" else "")
        return real_build(service, version, http=SubjectHttp(credentials.subject), cache_discovery=False,
                          static_discovery=True, client_options=ClientOptions(api_endpoint=endpoint), **kw)

    real_install = google_client.install_send_safe_http

    def install(client: Any, *, timeout: float) -> Any:  # noqa: ANN401
        subject = getattr(getattr(client, "_http", None), "subject", None)
        out = real_install(client, timeout=timeout)
        http = getattr(out, "_http", None)
        if subject is not None and http is not None and not isinstance(http, SubjectHttp):
            http.request = with_bearer(http.request, subject)
        return out

    monkeypatch.setattr(service_account.Credentials, "from_service_account_info", classmethod(credentials))
    monkeypatch.setattr(google_client, "build", build)
    monkeypatch.setattr(google_client, "install_send_safe_http", install)


UNPACED_RATE = 200


def unpaced(monkeypatch: pytest.MonkeyPatch, connector_cls: type, family: str) -> None:
    """The vendor's request limits lifted for one connector: the simulator has no limit, and Notion's and Slack's
    (about 3 requests a second) would spread one sync of a simulated workspace over tens of minutes. Both limits a
    request waits on are lifted: the connector's own (its declared ``resilienceConfig``) and the family's shared
    budget. Pacing only: retries, backoff on a 429 and everything else stay as shipped."""
    from app.services.rate_budget.families import OVERRIDES_ENV

    metadata = connector_cls._connector_metadata  # type: ignore[attr-defined]
    if metadata.get("resilienceConfig", {}).get("rate_limit") is not None:
        monkeypatch.setitem(metadata, "resilienceConfig", {**metadata["resilienceConfig"], "rate_limit": UNPACED_RATE})
    monkeypatch.setenv(OVERRIDES_ENV, json.dumps({family: {"rate": UNPACED_RATE, "burst": 2 * UNPACED_RATE}}))


async def bounded(name: str, work: Awaitable[Any], seconds: float = PHASE_S) -> Any:  # noqa: ANN401
    """``work``, or an AssertionError naming ``name`` and the stack of every task still waiting after ``seconds``."""
    task = asyncio.ensure_future(work)
    done, _ = await asyncio.wait({task}, timeout=seconds)
    if task in done:
        return task.result()
    out = io.StringIO()
    for t in asyncio.all_tasks():
        if t is not asyncio.current_task():
            print(f"--- {t.get_name()}", file=out)
            # A task's own stack holds only its outer frame; the awaits under it show where it really waits.
            step: Any = t.get_coro()
            for _ in range(40):
                frame = getattr(step, "cr_frame", None) or getattr(step, "ag_frame", None)
                if frame is None:
                    print(f"    awaiting {step!r}"[:300], file=out)
                    break
                print(f"    {frame.f_code.co_filename}:{frame.f_lineno} {frame.f_code.co_name}", file=out)
                step = getattr(step, "cr_await", None) or getattr(step, "ag_await", None)
    task.cancel()
    # A short grace only: work that holds on to its cancellation must not keep the report from being raised.
    await asyncio.wait({task}, timeout=5)
    if task.done() and not task.cancelled():
        with contextlib.suppress(Exception):
            task.exception()
    raise AssertionError(f"{name} did not end in {seconds:.0f} s; waiting tasks:\n{out.getvalue()[-6000:]}")


class Router:
    """Sends a connector's vendor hosts to the simulator, keeping the Host header, over every HTTP stack the
    connectors use (httpx, aiohttp, requests); refuses any other host that is not local, so a run never reaches a
    real vendor."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, routes: Callable[[str], bool]) -> None:
        parts = urlsplit(SIM)
        self.host, self.port = parts.hostname or "127.0.0.1", parts.port or 80
        self.monkeypatch, self.routes = monkeypatch, routes
        self.local = {*LOCAL, self.host}

    def _rewrite(self, url: str) -> str:
        parts = urlsplit(url)
        return urlunsplit(("http", f"{self.host}:{self.port}", parts.path, parts.query, ""))

    def _refuse(self, host: str) -> Exception:
        return ConnectionRefusedError(f"joint run: request to {host} refused (not a simulated host)")

    def install(self) -> None:
        router = self
        original_async = httpx.AsyncHTTPTransport.handle_async_request
        original_sync = httpx.HTTPTransport.handle_request

        def named(req: httpx.Request) -> str:
            # A connector's address guard may pin the resolved address and keep the name in the Host header.
            if router.routes(req.url.host):
                return req.url.host
            return req.headers.get("host", "").split(":")[0] or req.url.host

        def forwarded(req: httpx.Request) -> httpx.Request:
            headers = [(k, v) for k, v in req.headers.raw if k.lower() != b"host"] + [(b"Host", named(req).encode())]
            url = req.url.copy_with(scheme="http", host=router.host, port=router.port)
            return httpx.Request(req.method, url, headers=headers, stream=req.stream, extensions=req.extensions)

        async def handle_async(transport: httpx.AsyncHTTPTransport, req: httpx.Request) -> httpx.Response:
            if router.routes(named(req)):
                response = await original_async(transport, forwarded(req))
                response.request = req
                return response
            if req.url.host not in router.local:
                raise router._refuse(req.url.host)
            return await original_async(transport, req)

        def handle_sync(transport: httpx.HTTPTransport, req: httpx.Request) -> httpx.Response:
            if router.routes(named(req)):
                response = original_sync(transport, forwarded(req))
                response.request = req
                return response
            if req.url.host not in router.local:
                raise router._refuse(req.url.host)
            return original_sync(transport, req)

        original_aiohttp = aiohttp.ClientSession._request

        async def aiohttp_request(session: aiohttp.ClientSession, method: str, url: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            text = str(url)
            host = (urlsplit(text).hostname or "").lower()
            if router.routes(host):
                text = router._rewrite(text)
                kwargs["headers"] = {**dict(kwargs.pop("headers", None) or {}), "Host": host}
                kwargs.pop("ssl", None)
            elif host and host not in router.local:
                raise router._refuse(host)
            return await original_aiohttp(session, method, text, **kwargs)

        original_send = requests.adapters.HTTPAdapter.send

        def send(adapter: requests.adapters.HTTPAdapter, request: requests.PreparedRequest, *a: Any, **k: Any) -> Any:  # noqa: ANN401
            host = (urlsplit(request.url or "").hostname or "").lower()
            if router.routes(host):
                request.url = router._rewrite(request.url or "")
                request.headers["Host"] = host
            elif host and host not in router.local:
                raise router._refuse(host)
            return original_send(adapter, request, *a, **k)

        # A routed download reaches the simulator on this machine's address, which the streaming guard refuses as
        # this server. The simulator stands in for a public host, so its address is opened the way an operator
        # opens an internal host (WEB_CONNECTOR_ALLOWED_HOSTS), and for nothing else.
        opened = address_guard._allowed_hosts() | {router.host}
        self.monkeypatch.setattr(address_guard, "_allowed_hosts", lambda: opened)
        self.monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_async)
        self.monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle_sync)
        self.monkeypatch.setattr(aiohttp.ClientSession, "_request", aiohttp_request)
        self.monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)


class Producer:
    async def initialize(self) -> None:
        return None

    async def send_message(self, topic: str, payload: Any, key: str | None = None) -> bool:  # noqa: ANN401
        return True

    async def send_messages(self, topic: str, messages: list, **_: Any) -> list[bool]:  # noqa: ANN401
        return [True] * len(messages)

    async def cleanup(self) -> None:
        return None


class Notifications:
    async def publish_notification(self, **_: Any) -> bool:  # noqa: ANN401
        return True


class StreamedText:
    """The text step's searches over what the connector streamed for each record: one chunk per record, the
    words matched as the lexical index matches them (whole words, case aside). The ranking scores a record by how
    many of the question's words its text holds; it stands in for the vector store, which this run does not start."""

    def __init__(self) -> None:
        self.text: dict[str, str] = {}  # virtual record id -> streamed text
        self.owner: dict[str, str] = {}  # virtual record id -> record id

    def add(self, record_id: str, virtual_record_id: str, text: str) -> None:
        self.text[virtual_record_id], self.owner[virtual_record_id] = text, record_id

    def exact_cap(self) -> int:
        return 100_000

    async def count_points(self, virtual_record_ids: list[str]) -> int:
        return sum(1 for v in virtual_record_ids if v in self.text)

    async def hybrid(self, query: str, virtual_record_ids: list[str] | None, *, exact: bool, limit: int,
                     dense_by: float | None = None) -> Hits:
        words = set(_WORD.findall(query.casefold()))
        scope = self.text if virtual_record_ids is None else {v: self.text[v] for v in virtual_record_ids if v in self.text}
        scored = sorted(((len(words & set(_WORD.findall(t.casefold()))), v) for v, t in scope.items()), key=lambda s: -s[0])
        return Hits([(self.owner[v], v) for score, v in scored if score][:limit])

    async def lexical(self, word: str, virtual_record_ids: list[str] | None) -> LexicalSearchResult:
        scope = self.text if virtual_record_ids is None else {v: self.text[v] for v in virtual_record_ids if v in self.text}
        hits = [LexicalHit(virtual_record_id=v, text=t, score=1.0) for v, t in scope.items()
                if word.casefold() in _WORD.findall(t.casefold())]
        return LexicalSearchResult(hits=[hits], capped=[False], empty_query=[False])


class Org:
    """One org on one store: its users, its connectors, and questions asked as a member."""

    def __init__(self, provider: Any, org: str, logger: logging.Logger) -> None:  # noqa: ANN401
        self.p, self.org, self.logger = provider, org, logger
        self.config = InMemoryConfigService()
        self.user_key: dict[str, str] = {}  # email -> user node id
        self.processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, provider), self.config)
        self.processor.org_id = org
        self.processor.messaging_producer = Producer()
        self.text = StreamedText()
        self.connectors: dict[str, Any] = {}

    async def setup(self, people: Iterable[tuple[str, str]]) -> None:
        """The org and one active member per (email, name); every member uses every connector added later."""
        await self.config.set_config("/services/platform/settings", {"featureFlags": {"ENABLE_SOFT_DELETE": False}})
        assert await self.p.batch_upsert_nodes([{"id": self.org, "name": "Joint", "accountType": "enterprise",
                                                 "isActive": True, "createdAtTimestamp": TS, "updatedAtTimestamp": TS}],
                                               collection=CollectionNames.ORGS.value)
        for address, name in people:
            email = address.lower()
            if not email or email in self.user_key:
                continue
            key = f"u-{uuid.uuid4().hex[:12]}"
            assert await self.p.batch_upsert_nodes([{
                "id": key, "userId": f"user-{key}", "orgId": self.org, "email": email, "fullName": name or email,
                "isActive": True, "createdAtTimestamp": TS, "updatedAtTimestamp": TS}], collection=CollectionNames.USERS.value)
            assert await self.p.batch_create_edges([{
                "from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": self.org,
                "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION",
                "createdAtTimestamp": TS, "updatedAtTimestamp": TS}], collection=CollectionNames.BELONGS_TO.value)
            with contextlib.suppress(Exception):
                await self.p.add_user_to_all_team(self.org, key)
            self.user_key[email] = key

    async def add_connector(self, cls: type, kind: str, app_group: str, *, auth: dict[str, Any],
                            credentials: dict[str, Any] | None = None, sync: dict[str, Any] | None = None,
                            indexing: dict[str, Any] | None = None, scope: str = "team", created_by: str = "it-admin",
                            init: bool = True) -> Any:  # noqa: ANN401
        """A connector as the factory builds one: its config stored, its app node and user links written, the services
        injected, then ``init()``."""
        app_id = f"{kind.lower().replace(' ', '-')}-{uuid.uuid4().hex[:8]}"
        await self.config.set_config(f"/services/connectors/{app_id}/config", {
            "auth": auth, "credentials": credentials or {},
            "filters": {"sync": {"values": sync or {}}, "indexing": {"values": indexing or {}}}})
        assert await self.p.batch_upsert_nodes([{
            "id": app_id, "orgId": self.org, "name": kind, "type": kind, "appGroup": app_group, "scope": scope,
            "isActive": True, "isConfigured": True, "isAuthenticated": True, "authType": auth.get("authType", "API_TOKEN"),
            "createdBy": created_by, "createdAtTimestamp": TS, "updatedAtTimestamp": TS}],
            collection=CollectionNames.APPS.value)
        # Every member uses the connector, as the access read of a question finds it (``get_entity_access_context``).
        assert await self.p.batch_create_edges([{
            "from_id": key, "from_collection": CollectionNames.USERS.value, "to_id": app_id,
            "to_collection": CollectionNames.APPS.value, "syncState": "COMPLETED", "lastSyncUpdate": TS,
            "createdAtTimestamp": TS, "updatedAtTimestamp": TS} for key in self.user_key.values()],
            collection=CollectionNames.USER_APP_RELATION.value)
        connector = cls(self.logger, self.processor, GraphDataStore(self.logger, self.p), self.config, app_id, scope,
                        created_by)

        async def notify(**_: Any) -> None:  # noqa: ANN401
            return None

        connector.notify = notify
        connector._notification_service = Notifications()
        if init:
            assert await connector.init() is not False, f"{kind}: init() failed"
        self.connectors[app_id] = connector
        return connector

    async def full_sync(self, connector: Any) -> None:  # noqa: ANN401
        """A full sync as the platform runs one: sync points forgotten, then what the sync did not see is unlinked."""
        app_id = connector.connector_id
        await self.p.delete_sync_points_by_connector_id(connector_id=app_id)
        processor, seen = _begin_full_sync_run(connector, app_id)
        try:
            await bounded("sync", connector.run_sync())
            await _unlink_what_full_sync_missed(connector, app_id, self.p, self.logger, seen)
        finally:
            with contextlib.suppress(Exception):
                processor.end_full_sync_run(app_id, seen)

    async def records(self, app_id: str) -> list[dict[str, Any]]:
        docs = await self.p.get_nodes_by_filters(CollectionNames.RECORDS.value, {"connectorId": app_id})
        return [{**d, "id": d.get("id") or d.get("_key")} for d in docs
                if not d.get("isDeleted") and not d.get("isPlaceholder")]

    async def index(self, connector: Any, *, kinds: set[str] | None = None,  # noqa: ANN401
                    skip: set[str] = frozenset()) -> dict[str, str]:
        """Indexing, played: every record of the connector (of ``kinds`` record types) is streamed as the indexing
        service streams it, its text kept for the text step, then marked COMPLETED with a virtual record id. Returns
        record id -> external id of the records streamed. ``skip``: external ids left unread."""
        streamed: dict[str, str] = {}
        for doc in await self.records(connector.connector_id):
            if kinds is not None and doc.get("recordType") not in kinds:
                continue
            if doc["externalRecordId"] in skip:
                continue
            # Read as the stream route reads it (get_record_or_503): the typed record, with its type's own fields.
            record = await self.p.get_record_by_id(doc["id"], raise_on_error=True)
            assert record is not None, doc["externalRecordId"]
            # A folder has no content to read. isFile is stored with the file's own fields, not on the record itself.
            if getattr(record, "is_file", True) is False:
                continue
            async def read(record: Any = record) -> list[Any]:  # noqa: ANN401
                with streaming_for_indexing():
                    response = await connector.stream_record(record)
                    return [c async for c in response.body_iterator]

            chunks = await bounded(f"stream {doc['externalRecordId']}", read(), 120)
            text = b"".join(c if isinstance(c, bytes) else str(c).encode() for c in chunks).decode(errors="replace")
            vrid = doc.get("virtualRecordId") or f"vr-{doc['id']}"
            await self.p.update_node(doc["id"], CollectionNames.RECORDS.value,
                                     {"indexingStatus": "COMPLETED", "virtualRecordId": vrid})
            self.text.add(doc["id"], vrid, text)
            streamed[doc["id"]] = doc["externalRecordId"]
        return streamed

    async def context(self, email: str) -> EntityAccessContext:
        return await get_entity_access_context(self.p, org_id=self.org, user_id=f"user-{self.user_key[email.lower()]}")

    async def ask(self, email: str, apps: list[str], query: dict[str, Any]) -> tuple[RecordQueryResult, TextOutcome | None]:
        """A question asked as ``email`` over ``apps``: the engine's answer, then its text step over the matches."""
        parsed = RecordQuery.model_validate({"limit": 50, **query})
        result = await run_record_query(self.p, await self.context(email), parsed, deadline_seconds=120, apps=apps,
                                        people_and_companies=True)
        if parsed.text is None:
            return result, None
        matches = [Match(str(r["_key"]), str(r["virtualRecordId"]) if r.get("virtualRecordId") else None,
                         has_searchable_text(r)) for r in result.matched_rows]
        outcome = await run_text_step(parsed.text, matches, self.text, approximate=result.approximate, limit=50,
                                      deadline_seconds=30)
        return result, outcome


def exact(result: RecordQueryResult) -> bool:
    """Whether the engine says its total is exact: nothing stopped it, nothing withholds "exact", nothing unjudged."""
    return not result.approximate and not result.not_exact and not result.unknown and not result.stopped


def phrase_count(outcome: TextOutcome | None, phrase: str) -> tuple[int, bool]:
    assert outcome is not None
    found = next(c for c in outcome.contains if c.phrase.casefold() == phrase.casefold())
    return found.count, found.complete

