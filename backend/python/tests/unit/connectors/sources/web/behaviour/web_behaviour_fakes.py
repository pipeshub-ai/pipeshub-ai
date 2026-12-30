"""Fakes for behaviour tests of the Web connector.

Everything the connector talks to outside our own code is faked at its edge:

* The websites it crawls are a small aiohttp app served on a Unix socket. Every
  ``aiohttp.ClientSession`` opened during a test is pointed at that socket, so the
  real fetch chain (HEAD size check, GET, redirects, 429/503 backoff) runs over
  real HTTP without touching the network. The optional curl_cffi and cloudscraper
  strategies are switched off, as if those libraries were not installed.
* The headless browser is a stand-in for crawl4ai's ``AsyncWebCrawler`` that
  renders pages from the same fake websites, so ``Crawl4AIFetcher``'s own
  thread, semaphore and dispatcher code still runs.
* Our own services (records database, sync checkpoints, config, the storage
  service and notifications) are in-memory, so a second sync sees what the
  first one wrote.

Waits are taken on a virtual clock: they are recorded, not slept.
"""

from __future__ import annotations

import asyncio
import json
import math
import shutil
import socket
import sys
import tempfile
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlparse

import aiohttp
from aiohttp import web
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

from app.connectors.sources.web import address_guard, crawl4ai_fetcher, fetch_strategy
from app.services.resource_governor.models import ResourceSnapshot

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import pytest

    from app.config.constants.arangodb import DeleteSource
    from app.connectors.sources.web.connector import WebConnector
    from app.models.entities import FileRecord, Record

STORAGE_HOST = "storage.test"
HEAD_HANGS_UP = -1  # a ``head_status`` meaning the site drops HEAD requests without answering
CONNECTOR_ID = "web-1"
START_URL = "http://site.test/"
# Every fake host resolves here, except INTRANET_HOST; the fake clients report it as the address they reached.
SITE_ADDRESS = "93.184.215.14"
INTRANET_HOST = "intranet.test"
INTRANET_ADDRESS = "10.0.0.7"
# What crawl4ai reports for every page once Playwright's driver process has exited.
DRIVER_GONE = (
    "Unexpected error in _crawl_web at line 565 in wrap_api_call\n"
    "Error: BrowserContext.new_page: Connection closed while reading from the driver"
)
_real_sleep = asyncio.sleep


MakeConnector = Callable[..., Awaitable["WebConnector"]]


def html_page(title: str, *links: str, text: str = "", body: str = "") -> bytes:
    anchors = "".join(f'<a href="{href}">{href}</a> ' for href in links)
    return (
        f"<html><head><title>{title}</title></head><body>"
        f"<h1>{title}</h1><p>{text or 'Content of ' + title}</p>{body}<div>{anchors}</div>"
        "</body></html>"
    ).encode()


@dataclass
class Page:
    body: bytes = b""
    status: int = 200
    content_type: str | None = "text/html; charset=utf-8"
    headers: dict[str, str] = field(default_factory=dict)
    location: str | None = None
    chunked: bool = False
    # What a browser sees after scripts run; default to ``body`` and ``status``.
    rendered: bytes | None = None
    rendered_status: int | None = None
    # Visible text length before scripts run, as the CSR probe measures it.
    pre_render_text_len: int | None = None
    # Close the connection without answering, like a server that went away.
    hang_up: bool = False
    # Chromium aborts navigating onto this file (net::ERR_ABORTED), and crawl4ai raises.
    browser_aborts: bool = False
    # Loading it takes the whole browser down, every time (a renderer bug, or out of memory).
    kills_browser: bool = False
    # What a HEAD gets instead of the page's usual answer, e.g. 405 from a site without HEAD.
    head_status: int | None = None
    # A cookie ("name=value") the request must carry, else 403: set by an earlier redirect.
    requires_cookie: str | None = None
    # Served behind a Cloudflare-style challenge that only the cloudscraper fake can solve.
    cloudflare_challenge: bool = False
    # Where the solved challenge sends the scraper; the page itself by default.
    cloudflare_challenge_redirect: str | None = None


    # Validators: sent with the page, and a matching If-None-Match / If-Modified-Since gets a 304.
    etag: str | None = None
    last_modified: str | None = None


def _key(url: str) -> str:
    parsed = urlparse(url)
    path = parsed.path or "/"
    return f"{(parsed.hostname or '').lower()}{path}{'?' + parsed.query if parsed.query else ''}"


class FakeWeb:
    """A few in-memory websites plus the PipesHub storage service.

    Pages are keyed by host + path + query. A page may be a list of ``Page``
    objects, answered one per GET (the last one repeats), which is how
    "fails twice, then works" is staged. Unknown URLs get a 404.
    """

    def __init__(self) -> None:
        self._pages: dict[str, Page | list[Page]] = {}
        self._lock = threading.Lock()
        self.requests: list[tuple[str, str]] = []
        self.user_agents: list[str] = []  # the User-Agent of each request in ``requests``
        # (url, headers) of each request in ``requests``, header names lower-cased.
        self.request_headers: list[tuple[str, dict[str, str]]] = []
        self.clients: list[tuple[str, str]] = []  # (fake client, url) for curl_cffi / cloudscraper requests
        self.challenges_solved: list[str] = []
        self.served: list[tuple[str, str, str]] = []  # (client, method, url) for every answered request
        self.not_modified: list[str] = []
        self.browser_visits: list[str] = []
        self.browser_context_keys: list[str | None] = []  # the context each of ``browser_visits`` loaded in
        self.browser_loaded: list[str] = []  # every address the browser requested, redirect hops included
        self.browser_starts = 0
        self.browser_broken = False
        self.browser_dies_after: int | None = None  # page loads until the running browser dies, once
        self.browser_stays_dead = False  # ...and no new one can be launched
        self._browser_dead_up_to = 0
        self.storage_docs: dict[str, bytes] = {}
        self.storage_uploads: list[str] = []
        self.storage_buffer_updates: list[str] = []
        self.storage_deletes: list[str] = []
        self.storage_down = False
        self._doc_seq = 0

    def add(self, url: str, page: Page | list[Page]) -> "FakeWeb":
        self._pages[_key(url)] = page
        return self

    def html(self, url: str, title: str, *links: str, text: str = "", **page_kw: object) -> "FakeWeb":
        return self.add(url, Page(body=html_page(title, *links, text=text), **page_kw))

    def redirect(self, url: str, to: str, status: int = 302) -> "FakeWeb":
        return self.add(url, Page(status=status, location=to, content_type=None))

    def remove(self, url: str) -> None:
        self._pages.pop(_key(url), None)

    def gets(self, url: str) -> int:
        return sum(1 for method, u in self.requests if method == "GET" and _key(u) == _key(url))

    def fetched_urls(self) -> set[str]:
        """Pages fetched, leaving out the crawler's robots.txt and sitemap reads."""
        return {
            u for method, u in self.requests
            if method == "GET" and not u.endswith(("/robots.txt", "/sitemap.xml", "/sitemap_index.xml"))
        }

    def _current(self, url: str, consume: bool) -> Page:
        with self._lock:
            entry = self._pages.get(_key(url))
            if entry is None:
                return Page(status=404, body=b"<html><body>Not found</body></html>")
            if isinstance(entry, list):
                if consume and len(entry) > 1:
                    return entry.pop(0)
                return entry[0]
            return entry

    # -- HTTP side -------------------------------------------------------

    def answer(self, method: str, url: str, request_headers: dict, via: str = "aiohttp") -> tuple[int, dict, bytes, Page] | None:
        """The site's answer to one request, shared by the HTTP server and the fake clients.

        None means the connection is dropped without an answer.
        """
        self.requests.append((method, url))
        self.served.append((via, method, url))
        self.user_agents.append(next((str(v) for k, v in request_headers.items() if k.lower() == "user-agent"), ""))
        self.request_headers.append((url, {str(k).lower(): str(v) for k, v in request_headers.items()}))
        page = self._current(url, consume=method == "GET")
        if method == "HEAD" and page.head_status is not None:
            return None if page.head_status == HEAD_HANGS_UP else (page.head_status, {}, b"", page)
        if page.hang_up:
            return None
        sent_cookies = next((str(v) for k, v in request_headers.items() if k.lower() == "cookie"), "")
        if page.requires_cookie and page.requires_cookie not in sent_cookies:
            return 403, {"Content-Type": "text/plain"}, b"cookie missing", page
        if page.cloudflare_challenge and "cf_clearance=" not in sent_cookies:
            return 403, {"Content-Type": "text/html"}, b"<html>Just a moment...</html>", page
        headers = dict(page.headers)
        if page.etag:
            headers["ETag"] = page.etag
        if page.last_modified:
            headers["Last-Modified"] = page.last_modified
        sent = {k.lower(): str(v) for k, v in request_headers.items()}
        if page.status == 200 and (
            (page.etag and sent.get("if-none-match") == page.etag)
            or (page.last_modified and sent.get("if-modified-since") == page.last_modified)
        ):
            if method == "GET":
                self.not_modified.append(url)
            return 304, headers, b"", page
        if page.location:
            headers["Location"] = page.location
        if page.content_type:
            headers["Content-Type"] = page.content_type
        # A HEAD gets the body too: aiohttp drops it but keeps its Content-Length, as a real server would.
        return page.status, headers, page.body, page

    async def handle(self, request: web.Request) -> web.StreamResponse:
        host = (request.host or "").split(":")[0].lower()
        if host == STORAGE_HOST:
            return await self._storage(request)
        answered = self.answer(request.method, f"http://{host}{request.path_qs}", dict(request.headers))
        if answered is None:
            assert request.transport is not None
            request.transport.abort()
            raise ConnectionResetError("fake site hung up")
        status, headers, body, page = answered
        if page.chunked and status == page.status:
            response = web.StreamResponse(status=status, headers=headers)
            response.enable_chunked_encoding()
            await response.prepare(request)
            if request.method != "HEAD":
                await response.write(body)
            await response.write_eof()
            return response
        return web.Response(status=status, body=body, headers=headers)

    async def _storage(self, request: web.Request) -> web.StreamResponse:
        if self.storage_down:
            return web.Response(status=500, text="storage unavailable")
        path = request.path
        if request.method == "POST" and path == "/api/v1/document/internal/upload":
            form = await request.post()
            upload = form["file"]
            self._doc_seq += 1
            doc_id = f"doc-{self._doc_seq}"
            self.storage_docs[doc_id] = upload.file.read()  # type: ignore[union-attr]
            self.storage_uploads.append(doc_id)
            return web.json_response({"_id": doc_id})
        if request.method == "PUT" and path.endswith("/buffer"):
            doc_id = path.split("/")[-2]
            form = await request.post()
            self.storage_docs[doc_id] = form["file"].file.read()  # type: ignore[union-attr]
            self.storage_buffer_updates.append(doc_id)
            return web.Response(status=200)
        if request.method == "GET" and path.endswith("/buffer"):
            doc_id = path.split("/")[-2]
            if doc_id not in self.storage_docs:
                return web.Response(status=404)
            return web.Response(body=self.storage_docs[doc_id], content_type="application/octet-stream")
        if request.method == "DELETE" and path.startswith("/api/v1/document/internal/"):
            doc_id = path.rsplit("/", 1)[-1]
            self.storage_deletes.append(doc_id)
            self.storage_docs.pop(doc_id, None)
            return web.Response(status=204)
        if request.method == "GET" and path.endswith("/download"):
            doc_id = path.split("/")[-2]
            return web.json_response({"signedUrl": f"http://{STORAGE_HOST}/signed/{doc_id}"})
        return web.Response(status=404)

    # -- Browser side ----------------------------------------------------

    def kill_browser(self) -> None:
        """Every browser launched so far loses its driver process."""
        self._browser_dead_up_to = self.browser_starts
        if self.browser_stays_dead:
            self.browser_broken = True

    def browser_is_dead(self, launch: int) -> bool:
        if self.browser_dies_after is not None and len(self.browser_visits) >= self.browser_dies_after:
            self.browser_dies_after = None
            self.kill_browser()
        return 0 < launch <= self._browser_dead_up_to  # 0: a crawler that was never started

    def render(self, url: str) -> tuple[str, Page]:
        """What a browser ends up showing for ``url``, following redirects."""
        for _ in range(10):
            self.browser_loaded.append(url)
            page = self._current(url, consume=True)
            if page.location and 300 <= page.status < 400:
                url = urljoin(url, page.location)
                continue
            return url, page
        return url, Page(status=508)


def isolate_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only Unix sockets (the fake websites) may be connected to; every host resolves to
    SITE_ADDRESS except INTRANET_HOST."""
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def _guard(sock: socket.socket, address: object) -> None:
        if sock.family != socket.AF_UNIX:
            raise AssertionError(f"test tried to reach the network: {address!r}")

    def connect(sock: socket.socket, address: object) -> None:
        _guard(sock, address)
        return real_connect(sock, address)

    def connect_ex(sock: socket.socket, address: object) -> int:
        _guard(sock, address)
        return real_connect_ex(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)

    def resolve_to_fake_site(host: str, port: object, *args: object, **kwargs: object) -> list[tuple]:
        address = INTRANET_ADDRESS if host == INTRANET_HOST else SITE_ADDRESS
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve_to_fake_site)
    # As if curl_cffi and cloudscraper were not installed: the aiohttp strategy serves every fetch.
    monkeypatch.setattr(fetch_strategy, "_CURL_PROFILES", [])
    monkeypatch.setitem(sys.modules, "cloudscraper", None)


@asynccontextmanager
async def serve_fake_web(fake: FakeWeb, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FakeWeb]:
    """Serve ``fake`` on a Unix socket and point every ``aiohttp.ClientSession`` at it."""
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", fake.handle)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    sock_dir = tempfile.mkdtemp(prefix="webfake-")
    sock_path = f"{sock_dir}/site.sock"
    await web.UnixSite(runner, sock_path).start()

    real_session = aiohttp.ClientSession

    async def resolve_as_guarded(request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType) -> aiohttp.ClientResponse:
        await address_guard.resolve_target(str(request.url))
        return await handler(request)

    def session_on_fake_web(*args: object, **kwargs: object) -> aiohttp.ClientSession:
        if isinstance(kwargs.get("connector"), aiohttp.TCPConnector):
            # The Unix socket skips the guarded session's resolver, so make its check here.
            kwargs["middlewares"] = (*kwargs.get("middlewares", ()), resolve_as_guarded)
        kwargs["connector"] = aiohttp.UnixConnector(path=sock_path)
        return real_session(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(aiohttp, "ClientSession", session_on_fake_web)
    try:
        yield fake
    finally:
        await runner.cleanup()
        shutil.rmtree(sock_dir, ignore_errors=True)


@asynccontextmanager
async def serve_fake_browser(site: FakeWeb, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FakeWeb]:
    """crawl4ai's browser renders from ``site``; the shared fetcher starts fresh and is closed after."""
    monkeypatch.setattr(crawl4ai_fetcher, "AsyncWebCrawler", browser_crawler_class(site))
    monkeypatch.setattr(crawl4ai_fetcher, "AsyncPlaywrightCrawlerStrategy", lambda **kw: SimpleNamespace(**kw, set_hook=lambda *_: None))
    monkeypatch.setattr(crawl4ai_fetcher, "UndetectedAdapter", lambda: SimpleNamespace())
    monkeypatch.setattr(crawl4ai_fetcher, "build_probe", FakeMemoryProbe)
    monkeypatch.setenv("WEB_BROWSER_MAX_PAGES", "5")
    monkeypatch.setattr(crawl4ai_fetcher, "_shared_instance", None)
    monkeypatch.setattr(crawl4ai_fetcher, "_ref_count", 0)
    monkeypatch.setattr(crawl4ai_fetcher, "_shared_lock", None)
    monkeypatch.setattr(crawl4ai_fetcher, "_idle_close", None)
    try:
        yield site
    finally:
        await crawl4ai_fetcher.close_shared_fetcher()


def browser_crawler_class(site: FakeWeb) -> type:
    """A stand-in for ``crawl4ai.AsyncWebCrawler`` that renders from ``site``."""

    class FakeBrowserCrawler:
        def __init__(self, *_, **__) -> None:
            self.started = False
            self.launch = 0

        async def start(self) -> None:
            site.browser_starts += 1
            self.launch = site.browser_starts
            if site.browser_broken:
                raise RuntimeError("BrowserType.launch: Executable doesn't exist")
            self.started = True

        async def close(self) -> None:
            self.started = False

        async def arun(self, url: str, config: object = None, **_: object) -> SimpleNamespace:
            if site.browser_is_dead(self.launch):
                return SimpleNamespace(url=url, redirected_url=url, html="", success=False, status_code=None,
                                       error_message=DRIVER_GONE, crawl_stats=None, js_execution_result=None)
            site.browser_visits.append(url)
            # crawl4ai keys a context by its run config, which carries the key as the proxy username.
            site.browser_context_keys.append(getattr(getattr(config, "proxy_config", None), "username", None))
            final_url, page = site.render(url)
            if page.kills_browser:
                site.kill_browser()
                return SimpleNamespace(url=url, redirected_url=url, html="", success=False, status_code=None,
                                       error_message=DRIVER_GONE, crawl_stats=None, js_execution_result=None)
            if page.browser_aborts:
                raise RuntimeError(f"Failed on navigating ACS-GOTO:\nPage.goto: net::ERR_ABORTED at {url}")
            if page.hang_up:
                return SimpleNamespace(url=url, redirected_url=url, html="", success=False, status_code=None,
                                       error_message="net::ERR_EMPTY_RESPONSE", crawl_stats=None,
                                       js_execution_result=None)
            browser_headers = {"content-type": page.content_type} if page.content_type else {}
            status = page.rendered_status if page.rendered_status is not None else page.status
            if page.rendered is not None:
                html = page.rendered.decode("utf-8", "replace")
            elif page.content_type and "html" not in page.content_type:
                # A browser shows a file in its viewer; the file's bytes never reach the page HTML.
                html = f'<html><body><embed type="{page.content_type}" src="{final_url}"></body></html>'
            else:
                html = page.body.decode("utf-8", "replace")
            text_len = len(BeautifulSoup(html, "html.parser").get_text(strip=True)) if html else 0
            pre = page.pre_render_text_len if page.pre_render_text_len is not None else text_len
            ok = status < 400
            return SimpleNamespace(
                # Like crawl4ai's CrawlResult: ``url`` is what was asked for, ``redirected_url`` where it landed.
                url=url,
                redirected_url=final_url,
                html=html,
                success=ok,
                status_code=status,
                error_message=None if ok else f"Failed on navigating ACS-GOTO: HTTP {status}",
                crawl_stats=None,
                js_execution_result={"success": True, "results": [{"preLen": pre, "postLen": text_len}]},
                response_headers=browser_headers,
            )

        async def arun_many(self, urls: list[str], config: object = None, dispatcher: object = None, **_: object) -> list[object]:
            task_results = await dispatcher.run_urls(crawler=self, urls=urls, config=config)  # type: ignore[attr-defined]
            return [r if isinstance(r, BaseException) else r.result for r in task_results]

    return FakeBrowserCrawler


class FakeMemoryProbe:
    """The container's resources as the browser's sizing and memory gate read them: plenty, unless set."""

    def __init__(self, limit_mb: int = 16_384, used_mb: int = 1_024, cpus: float = 8.0) -> None:
        self.limit_mb, self.used_mb, self.cpus = limit_mb, used_mb, cpus
        self.reads = 0

    def snapshot(self) -> ResourceSnapshot:
        self.reads += 1
        mb = 1024 * 1024
        return ResourceSnapshot(
            cpu_quota=self.cpus, cpu_utilisation=None, cpu_throttled_ratio=None, cpu_pressure=None,
            mem_limit_bytes=self.limit_mb * mb, mem_working_set_bytes=self.used_mb * mb, source="fake",
        )


class VirtualClock:
    """Stands in for ``asyncio`` inside the connector and fetch modules.

    ``sleep`` records the delay and advances a virtual clock instead of
    waiting; ``get_event_loop().time()`` reads that clock alone. Everything
    else is the real ``asyncio``.

    The clock starts at a fixed time and moves only on ``sleep``: mixed with the
    loop's real time, a wait computed as ``deadline - now`` came out as
    14.999999999999972 instead of 15.0 on hosts whose monotonic clock is large.
    """

    START = 1_000.0

    def __init__(self) -> None:
        self.offset = 0.0
        self.sleeps: list[float] = []

    def __getattr__(self, name: str) -> object:
        return getattr(asyncio, name)

    def slept(self, seconds: float) -> bool:
        """Whether some sleep was ``seconds`` long. Waits are computed as differences of
        clock readings, so they are compared within float rounding, never exactly."""
        return any(math.isclose(delay, seconds, abs_tol=1e-6) for delay in self.sleeps)

    async def sleep(self, delay: float, result: object = None) -> object:
        self.sleeps.append(delay)
        self.offset += max(delay, 0)
        await _real_sleep(0)
        return result

    def get_event_loop(self) -> SimpleNamespace:
        return SimpleNamespace(time=lambda: self.START + self.offset)


class FakeRecordsDb:
    """In-memory stand-in for ``DataSourceEntitiesProcessor``.

    Records are keyed by external id and copied on write, so a later sync sees
    exactly what an earlier one stored. Only the methods the Web connector
    calls exist; anything else raises ``AttributeError``.
    """

    def __init__(self, org_id: str = "org-1") -> None:
        self.org_id = org_id
        self.records: dict[str, Record] = {}
        self.new_batches: list[list[Record]] = []
        self.content_updates: list[Record] = []
        self.metadata_updates: list[Record] = []
        self.permission_updates: list[Record] = []
        self.deleted: list[str] = []
        self.restored: list[Record] = []
        self.attached: list[tuple[str, list[str]]] = []
        self.record_groups: list[Any] = []
        self.app_users: list[Any] = []
        self.team_app_edges: list[str] = []
        self.fail_writes = False
        self.unreadable_file_records: set[str] = set()
        # ENABLE_SOFT_DELETE on: a delete keeps the record, marked, and says so.
        self.soft_delete = False

    def _store(self, record: Record, *, publishes_event: bool = True) -> None:
        """A record in the trash comes back as the processor brings it back: only one the connector
        put there, and only on a write that publishes an index event."""
        from app.config.constants.arangodb import DeleteSource

        existing = self.records.get(record.external_record_id)
        held = existing or next((r for r in self.records.values() if r.id == record.id), None)
        if held is not None and held.is_deleted:
            if existing is None or not publishes_event or held.delete_source != DeleteSource.CONNECTOR:
                return
            self.restored.append(record)
        if existing is not None:
            record.id = existing.id
        # Records are upserted by id, so one stored under an older external id is replaced.
        self.records = {k: v for k, v in self.records.items() if v.id != record.id}
        self.records[record.external_record_id] = record.model_copy(deep=True)

    async def get_record_by_external_id(self, connector_id: str, external_record_id: str) -> Record | None:
        """Like the graph stores: the plain record, without the file fields (ETag, Last-Modified)."""
        from app.models.entities import Record

        stored = self.records.get(external_record_id)
        if stored is None:
            return None
        return Record.model_validate(stored.model_dump(include=set(Record.model_fields)))

    async def get_records_by_parent(
        self, connector_id: str, parent_external_record_id: str, record_type: str | None = None, **_: object,
    ) -> list[Record]:
        return [r.model_copy(deep=True) for r in self.records.values() if r.parent_external_record_id == parent_external_record_id]

    async def on_records_attached_to_parent(self, parent_record_id: str, record_ids: list[str]) -> None:
        self.attached.append((parent_record_id, list(record_ids)))

    async def get_records_in_record_group(
        self, connector_id: str, external_group_id: str, limit: int, after_key: str | None = None, **_: object,
    ) -> list[Record]:
        """One page of the group's live records, ordered by id, like the graph stores."""
        ordered = sorted(
            (
                r for r in self.records.values()
                if r.external_record_group_id == external_group_id and not r.is_deleted
            ),
            key=lambda r: r.id,
        )
        return [r for r in ordered if after_key is None or r.id > after_key][:limit]

    async def get_file_record_by_id(self, record_id: str) -> FileRecord | None:
        """None only when no file record is stored; a read that fails raises ``GraphQueryError``, as both providers do."""
        from app.exceptions.graph_db_exceptions import GraphQueryError
        from app.models.entities import FileRecord

        if record_id in self.unreadable_file_records:
            raise GraphQueryError(f"records database unavailable for {record_id}")
        stored = next((record for record in self.records.values() if record.id == record_id), None)
        return stored.model_copy(deep=True) if isinstance(stored, FileRecord) else None

    async def on_new_records(self, pairs: list[tuple[Record, list[Any]]]) -> None:
        if self.fail_writes:
            raise RuntimeError("records database unavailable")
        self.new_batches.append([rec for rec, _ in pairs])
        for record, _ in pairs:
            self._store(record)

    async def on_record_content_update(self, record: Record) -> None:
        self.content_updates.append(record)
        self._store(record)

    async def on_record_metadata_update(self, record: Record, *, content_follows: bool = False) -> None:
        self.metadata_updates.append(record)
        self._store(record, publishes_event=False)

    async def on_updated_record_permissions(self, record: Record, permissions: list[Any]) -> None:
        self.permission_updates.append(record)

    async def on_record_deleted(self, record_id: str, **_: object) -> bool:
        from app.config.constants.arangodb import DeleteSource

        self.deleted.append(record_id)
        if self.soft_delete:
            self.trash(record_id, DeleteSource.CONNECTOR)
            return True
        self.records = {k: v for k, v in self.records.items() if v.id != record_id}
        return False

    async def on_new_record_groups(self, groups: list[tuple[Any, list[Any]]]) -> None:
        self.record_groups.extend(groups)

    async def on_new_app_users(self, users: list[Any]) -> None:
        self.app_users.extend(users)

    async def ensure_team_app_edge(self, connector_id: str) -> None:
        self.team_app_edges.append(connector_id)

    async def get_user_by_user_id(self, user_id: str, **_: object) -> SimpleNamespace:
        return SimpleNamespace(id=user_id, email="owner@example.com", source_user_id=user_id,
                               org_id=self.org_id, full_name="Owner", is_active=True, title=None)

    def trash(self, record_id: str, source: DeleteSource) -> None:
        """Move a live record to the trash; one already there keeps who put it there."""
        self.records = {
            k: v.model_copy(update={"is_deleted": True, "delete_source": source})
            if v.id == record_id and not v.is_deleted else v
            for k, v in self.records.items()
        }

    def live_pages(self) -> dict[str, Record]:
        return {url: r for url, r in self.pages().items() if not r.is_deleted}

    def pages(self) -> dict[str, Record]:
        """Stored records for real pages, keyed by URL (ancestor placeholders left out)."""
        return {r.weburl: r for r in self.records.values() if not r.is_internal}

    def mark_indexed(self) -> None:
        """What the indexing service does once it has processed every record."""
        from app.config.constants.arangodb import ProgressStatus

        for record in self.records.values():
            if record.indexing_status != ProgressStatus.FAILED.value:
                record.indexing_status = ProgressStatus.COMPLETED.value


class FakeCheckpointStore:
    """In-memory sync-point collection behind ``DataStoreProvider.transaction()``."""

    def __init__(self) -> None:
        self.sync_points: dict[str, dict[str, Any]] = {}
        self.writes = 0

    async def get_sync_point(self, key: str, raise_on_error: bool = False) -> dict[str, Any] | None:
        return self.sync_points.get(key)

    async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
        self.writes += 1
        self.sync_points[key] = dict(data)

    async def delete_sync_point(self, key: str) -> None:
        self.sync_points.pop(key, None)

    @asynccontextmanager
    async def transaction(self, explicit: bool | None = None) -> AsyncIterator["FakeCheckpointStore"]:
        yield self


def assert_crash_left_no_checkpoint(checkpoints: FakeCheckpointStore) -> None:
    """A crawl that crashed advanced nothing the next sync resumes from; it only left its report."""
    import json

    for saved in checkpoints.sync_points.values():
        assert "timestamp" not in saved and "goneOnce" not in saved
        assert json.loads(saved["lastRun"])["outcome"] == "failed"


class FakeConfigService:
    """Serves the connector's config document, service endpoints and signing keys."""

    def __init__(self, connector_id: str, sync: dict[str, Any], filters: dict[str, Any] | None = None) -> None:
        self.connector_id = connector_id
        self.sync = sync
        self.filters = filters or {}

    async def get_config(self, path: str, default: object = None, use_cache: bool = True, **_: object) -> object:
        if path == f"/services/connectors/{self.connector_id}/config":
            return {"sync": dict(self.sync), "filters": json.loads(json.dumps(self.filters))}
        if path == "/services/endpoints":
            return {"storage": {"endpoint": f"http://{STORAGE_HOST}"}}
        if path == "/services/secretKeys":
            return {"scopedJwtSecret": "behaviour-test-secret-0123456789abcdef"}
        return default


class RecordingNotifications:
    """Connector notifications are published from background tasks; ``delivered`` lets them run."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def delivered(self) -> list[dict[str, Any]]:
        for _ in range(3):
            await _real_sleep(0)
        return self.sent

    async def publish_notification(self, **kwargs: object) -> None:
        self.sent.append(kwargs)


class FakeResponse:
    """The parts of a requests / curl_cffi response the fetcher reads."""

    def __init__(self, status: int, headers: dict, body: bytes, url: str) -> None:
        self.status_code = status
        self.headers = headers
        self.content = body
        self.url = url
        self.primary_ip = SITE_ADDRESS

    def iter_content(self, chunk_size: int = 65536) -> Iterator[bytes]:
        for start in range(0, len(self.content), chunk_size):
            yield self.content[start:start + chunk_size]

    def close(self) -> None:
        pass


def _deliver(response: FakeResponse, content_callback: Callable[[bytes], object]) -> FakeResponse:
    """What curl_cffi does with a content_callback: the body goes to the callback chunk by chunk and
    not to ``content``, and a callback that answers CURL_WRITEFUNC_ERROR aborts the transfer, which
    raises with the response read so far (curl error 23)."""
    from curl_cffi.curl import CURL_WRITEFUNC_ERROR
    from curl_cffi.requests.exceptions import RequestException

    chunks = list(response.iter_content(16384))
    response.content = b""
    for chunk in chunks:
        if content_callback(chunk) == CURL_WRITEFUNC_ERROR:
            raise RequestException("Failure writing output to destination", 23, response)
    return response


class FakeRequestsClient:
    """Stands in for a curl_cffi Session (and the base of the cloudscraper fake): a cookie jar and
    a GET that follows redirects unless told not to, answered by the fake site."""

    def __init__(self, site: "FakeWeb", label: str) -> None:
        self.site = site
        self.label = label
        self.cookies: dict[str, str] = {}
        self.adapters: dict[str, HTTPAdapter] = {"https://": HTTPAdapter()}

    def __enter__(self) -> "FakeRequestsClient":
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def close(self) -> None:
        pass

    def mount(self, prefix: str, adapter: HTTPAdapter) -> None:
        self.adapters[prefix] = adapter

    def _send(self, url: str, headers: dict | None) -> tuple[int, dict, bytes]:
        sent = dict(headers or {})
        if self.cookies:
            sent["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        self.site.clients.append((self.label, url))
        answered = self.site.answer("GET", url, sent, via=self.label)
        if answered is None:
            raise ConnectionError("fake site hung up")
        status, response_headers, body, _ = answered
        cookie = next((str(v) for k, v in response_headers.items() if k.lower() == "set-cookie"), None)
        if cookie:
            name, _, value = cookie.split(";", 1)[0].partition("=")
            self.cookies[name.strip()] = value.strip()
        return status, response_headers, body

    def get(self, url: str, headers: dict | None = None, timeout: object = None,
            allow_redirects: bool = True, stream: bool = False,
            content_callback: Callable[[bytes], object] | None = None) -> FakeResponse:
        for _ in range(11):
            status, response_headers, body = self._send(url, headers)
            location = response_headers.get("Location")
            if allow_redirects and status in (301, 302, 303, 307, 308) and location:
                url = urljoin(url, location)
                continue
            response = FakeResponse(status, response_headers, body, url)
            return response if content_callback is None else _deliver(response, content_callback)
        raise RuntimeError("too many redirects")


class FakeScraper(FakeRequestsClient):
    """cloudscraper 1.2.71's scraper: solving a challenge sets a clearance cookie, and the library
    then requests the challenge's redirect target itself (with the caller's allow_redirects for
    that one hop) and hands back whatever that URL answered, at that URL."""

    def get(self, url: str, headers: dict | None = None, timeout: object = None,
            allow_redirects: bool = True, stream: bool = False) -> FakeResponse:
        page = self.site._current(url, consume=False)
        if page.cloudflare_challenge and "cf_clearance" not in self.cookies:
            self.site.challenges_solved.append(url)
            self.cookies["cf_clearance"] = "solved"
            url = urljoin(url, page.cloudflare_challenge_redirect or url)
        return super().get(url, headers, timeout, allow_redirects, stream)
