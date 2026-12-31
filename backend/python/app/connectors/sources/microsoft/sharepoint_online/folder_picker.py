"""The folder filter's picker for SharePoint Online: every folder the sync can reach, a page at a time.

Without search text the picker walks what the sync walks: the sites site discovery finds (the root site, Graph's
site list and every subsite, or only the chosen sites under a site filter of In), each site's libraries as
``/sites/{id}/drives`` lists them (Site Pages and libraries the library filter leaves out are skipped), and the
folders of each library, depth first, through ``children`` listings. Microsoft Search is not used for that: its
relevance order changes between calls, so pages overlapped and folders went missing, and its index holds
folders the sync never reaches (Site Assets, personal OneDrive).

With search text the picker asks Microsoft Search for folders whose name starts with each word, sorted by
``DocId`` so pages never overlap, and keeps a hit only when its site and library are ones the walk would reach.
The index lags behind new folders, so a typed folder ID or link is read directly instead.

Every request spends at most ``PAGE_GRAPH_CALLS`` Graph calls and ``PAGE_SECONDS`` of wall-clock time, with at
most ``READS_AT_ONCE`` reads in flight. When either runs out the page holds what was found and the cursor goes
on from there. The cursor is opaque, versioned and checked: one that does not decode, belongs to other search
text, another page size or other site and library filters, or goes into a site or library the filters leave out
now, restarts the listing with a warning.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import logging
import math
import re
import time
import zlib
from collections import OrderedDict
from dataclasses import dataclass, replace
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import quote, unquote, urlparse

import httpx
from azure.core.exceptions import (
    ClientAuthenticationError,
    ServiceRequestError,
    ServiceResponseError,
)
from azure.identity import CredentialUnavailableError
from kiota_abstractions.api_error import APIError
from kiota_abstractions.base_request_configuration import RequestConfiguration
from kiota_http.middleware.options import RetryHandlerOption

from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.core.registry.filters import (
    FilterCollection,
    FilterOperator,
    FilterOption,
    FilterOptionsResponse,
    SyncFilterKey,
)
from app.connectors.sources.microsoft.common.sign_in_errors import (
    describe_sign_in_error,
)
from app.connectors.sources.microsoft.sharepoint_online.folder_scope import (
    folder_value,
    link_path,
    parse_folder_value,
    path_in_library,
)
from app.core.org_context import spawn_in_request
from app.utils import error_class
from app.utils.logging_fields import log_event
from harness_core.contracts.canonical_json import canonical_digest

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from app.connectors.sources.microsoft.sharepoint_online.connector import (
        SharePointConnector,
    )

T = TypeVar("T")

# The picker's own clock, so a test can move the page's time without moving the event loop's.
_now = time.monotonic

GRAPH = "https://graph.microsoft.com/v1.0"
# Graph calls one options request may make, and the wall-clock time it may take. A page cut short by either
# answers what it found and a cursor; the frontend asks again. 40 is one burst of SharePoint's shared rate
# budget (``microsoft_sharepoint`` in app.services.rate_budget.families: 10 a second, bursts of 40).
PAGE_GRAPH_CALLS = 40
PAGE_SECONDS = 20.0
# A saved-value lookup reads one folder per value (at most 100) and one site per distinct site.
LABEL_SECONDS = 20.0
READS_AT_ONCE = 6
# Reads the walk starts ahead of need only while more than this many calls remain for its own next read.
PREFETCH_RESERVE = 2
READ_ATTEMPTS = 3
# A throttle that asks for at most this long is waited out inside the request; a longer one answers 429.
THROTTLE_WAIT_SECONDS = 3.0
# Graph sends Retry-After with every 429; this is the wait answered when it does not.
DEFAULT_RETRY_AFTER_SECONDS = 10
CHILDREN_PAGE = 200
SEARCH_BATCH = 50
SEARCH_CALLS = 4
SEARCH_WORDS = 8
# A site read with this many libraries or subsites expanded may have more; they are then listed in full.
EXPANDED_CAP = 200
CACHE_SECONDS = 120.0
CACHE_ENTRIES = 1000

CURSOR_VERSION = 2
CURSOR_PREFIX = f"s{CURSOR_VERSION}."
# Folder levels above these are dropped from the cursor and found again by reading the folder's parent.
CURSOR_FOLDER_LEVELS = 12
CURSOR_TARGET_CHARS = 2000
MAX_CURSOR_CHARS = 6000
_MAX_CURSOR_JSON = 64 * 1024

_TRANSIENT = frozenset({
    HTTPStatus.INTERNAL_SERVER_ERROR, HTTPStatus.BAD_GATEWAY, HTTPStatus.SERVICE_UNAVAILABLE,
    HTTPStatus.GATEWAY_TIMEOUT,
})
_SKIPPED = frozenset({HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND})
_NO_SUCH_ITEM = frozenset({HTTPStatus.BAD_REQUEST, HTTPStatus.NOT_FOUND})
_NO_WAY_UP = _NO_SUCH_ITEM | {HTTPStatus.FORBIDDEN}
_SITE_ID = re.compile(r"[A-Za-z0-9.\-]+,[0-9A-Fa-f\-]{32,36},[0-9A-Fa-f\-]{32,36}")
_GRAPH_ID = re.compile(r"[A-Za-z0-9!_\-]{1,200}")
_WORD = re.compile(r"\w+")
_SITE_SELECT = "$select=id,name,displayName,webUrl"
_CHILD_SELECT = "$select=id,name,folder,package,remoteItem,parentReference"
_SEARCH_FIELDS = ["id", "name", "webUrl", "parentReference"]
_SEARCH_SORT = [{"name": "DocId", "isDescending": False}]
_FOLDER_KQL = "IsContainer:true AND contentclass:STS_ListItem_DocumentLibrary"


class PickerThrottled(RuntimeError):
    """Graph keeps throttling the app. ``status_code`` and ``retry_after_seconds`` are what the route reads to
    answer 429 with Retry-After (``stream_errors.connection_failure``)."""

    status_code = HTTPStatus.TOO_MANY_REQUESTS.value

    def __init__(self, retry_after_seconds: float | None) -> None:
        super().__init__("Microsoft Graph is throttling the app")
        self.retry_after_seconds = retry_after_seconds or DEFAULT_RETRY_AFTER_SECONDS


class SharePointUnreachable(ConnectionError):
    """Graph or Microsoft sign-in could not be reached after the retries; the route answers 502."""


class PickerPagingError(SharePointUnreachable):
    """Graph gave a listing's next link again in the same chain: following it would never end, and stopping there
    would report a cut listing as whole."""

    def __init__(self) -> None:
        super().__init__("Microsoft Graph repeated a page link")


class _Stop(Exception):
    """The page's budget ran out: answer what was found."""


class _OutOfTime(_Stop):
    pass


class _OutOfCalls(_Stop):
    pass


def _status(error: BaseException) -> int | None:
    status = getattr(error, "response_status_code", None)
    return status if isinstance(status, int) else None


def _retry_after(error: BaseException) -> float | None:
    headers = getattr(error, "response_headers", None)
    if headers is None:
        return None
    try:
        value = headers.get("Retry-After") or headers.get("retry-after")
    except AttributeError:
        return None
    text = str(value or "").strip()
    return float(text) if text.isdigit() else None


def _sign_in_refused(error: BaseException) -> BaseException:
    """What a failed token request answers: Microsoft down is an outage; anything else is for the admin to fix."""
    status = getattr(error, "status_code", None)
    if isinstance(status, int) and status >= HTTPStatus.INTERNAL_SERVER_ERROR:
        return SharePointUnreachable("Microsoft sign-in is unavailable")
    return ConnectorInitError(
        describe_sign_in_error(error)
        or "Microsoft refused the app's sign-in. Check the connector's credentials and the app's admin consent."
    )


@dataclass
class _Budget:
    deadline: float
    calls_left: int

    @classmethod
    def start(cls, seconds: float, calls: int) -> _Budget:
        return cls(_now() + seconds, calls)

    def left(self) -> float:
        return self.deadline - _now()


async def _settle(tasks: Iterable[asyncio.Future[Any]]) -> None:
    """Cancel what is still running and wait for it to end, so no read outlives the request that started it."""
    tasks = list(tasks)
    for task in tasks:
        if not task.done():
            task.cancel()
    for task in tasks:
        with contextlib.suppress(BaseException):
            await task


async def _all_of(work: Iterable[Awaitable[T]], name: str) -> list[T]:
    """Every result in the order given. When one fails (or the caller is cancelled) the others are cancelled and
    awaited before the failure goes up."""
    tasks = [spawn_in_request(item, name=name) for item in work]
    try:
        return list(await asyncio.gather(*tasks))
    finally:
        await _settle(tasks)


_NO_SDK_RETRY = RequestConfiguration(options=[RetryHandlerOption(delay=0, max_retries=0, should_retry=False)])


class _Reads:
    """Graph reads for one request: within its budget, a few at a time, retried here rather than in the SDK.

    The SDK's own retry waits out any Retry-After below three minutes, three times over, which no picker
    request can afford. Here a transient 5xx or a dropped connection is tried again while time allows, a short
    throttle is waited out, and a long one raises ``PickerThrottled``.
    """

    def __init__(self, connector: SharePointConnector, budget: _Budget) -> None:
        self.connector = connector
        self.budget = budget
        self.gate = asyncio.Semaphore(READS_AT_ONCE)
        self.calls = 0

    async def _limited(self, call: Callable[[RequestConfiguration], Awaitable[T]]) -> T:
        # The wait for the connector's rate limiter is the page's time too.
        async with self.connector.rate_limiter:
            return await call(_NO_SDK_RETRY)

    async def __call__(self, call: Callable[[RequestConfiguration], Awaitable[T]]) -> T:
        throttled: APIError | None = None
        for attempt in range(1, READ_ATTEMPTS + 1):
            if self.budget.calls_left <= 0:
                if throttled is not None:
                    # A sibling read spent the last call while this one waited out a throttle: the throttle and its
                    # interval are still what the caller answers, not a spent budget.
                    raise PickerThrottled(_retry_after(throttled)) from throttled
                raise _OutOfCalls()
            self.budget.calls_left -= 1
            self.calls += 1
            try:
                async with self.gate:
                    left = self.budget.left()
                    if left <= 0:
                        if throttled is not None:
                            # The page's time ran out before the retry could start: the throttle is the answer.
                            raise PickerThrottled(_retry_after(throttled)) from throttled
                        raise _OutOfTime()
                    throttled = None  # the retry starts: its own outcome is the answer from here
                    return await asyncio.wait_for(self._limited(call), left)
            except TimeoutError as e:  # asyncio.wait_for's: the page's time is spent
                paused = self.connector.resilience.pause_left() if self.connector.resilience is not None else 0
                if paused > 0:  # spent behind a throttle some other call of the connector met: that is the answer
                    raise PickerThrottled(math.ceil(paused)) from e
                raise _OutOfTime() from e
            except APIError as e:
                status, wait = _status(e), _retry_after(e)
                if status == HTTPStatus.TOO_MANY_REQUESTS or (status == HTTPStatus.SERVICE_UNAVAILABLE and wait):
                    # Waited out only when a call is left to try again: otherwise the throttle and its interval
                    # are what the caller answers.
                    if wait is not None and wait <= THROTTLE_WAIT_SECONDS and attempt < READ_ATTEMPTS \
                            and self.budget.calls_left > 0 and wait < self.budget.left() - 1:
                        throttled = e
                        await asyncio.sleep(wait)
                        continue
                    raise PickerThrottled(wait) from e
                if status in _TRANSIENT and attempt < READ_ATTEMPTS and self.budget.left() > attempt + 1:
                    await asyncio.sleep(0.5 * attempt)
                    continue
                raise
            except (httpx.TransportError, ServiceRequestError, ServiceResponseError) as e:
                if attempt < READ_ATTEMPTS and self.budget.left() > attempt + 1:
                    await asyncio.sleep(0.5 * attempt)
                    continue
                raise SharePointUnreachable("Microsoft Graph could not be reached") from e
            except (ClientAuthenticationError, CredentialUnavailableError) as e:
                raise _sign_in_refused(e) from e
        raise SharePointUnreachable("Microsoft Graph gave no answer")  # not reached: the last attempt raises


# ---- sites and libraries ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Library:
    drive_id: str
    name: str
    web_url: str


@dataclass(frozen=True)
class _SubSite:
    site_id: str
    name: str
    web_url: str


@dataclass(frozen=True)
class _Site:
    site_id: str
    name: str
    web_url: str
    libraries: tuple[_Library, ...]
    # Its direct subsites, by id; None when they must be listed on their own (the expanded read was refused).
    subsites: tuple[_SubSite, ...] | None


class PickerCache:
    """What the picker read lately, for a short while, so a scroll reads each site and each listing once: sites
    with their libraries, and the listings a page started ahead of need but did not reach.

    A site is held as Graph lists it, never as the filters judge it, so a filter saved since applies at once; a
    site Graph refused or does not have is held as None. Listings are held under the filters they were read with.
    """

    def __init__(self) -> None:
        self._entries: OrderedDict[str, tuple[float, object]] = OrderedDict()

    def get(self, key: str) -> tuple[bool, Any]:
        entry = self._entries.get(key)
        if entry is None:
            return False, None
        if entry[0] < _now():
            del self._entries[key]
            return False, None
        self._entries.move_to_end(key)
        return True, entry[1]

    def put(self, key: str, value: object) -> None:
        # Least recently used first out: a full cache of fresh entries keeps the ones a scroll still reads.
        self._entries.pop(key, None)
        while len(self._entries) >= CACHE_ENTRIES:
            self._entries.popitem(last=False)
        self._entries[key] = (_now() + CACHE_SECONDS, value)


@dataclass(frozen=True)
class _Scope:
    """What the saved site and library filters let the picker offer, judged as the sync judges it."""

    connector: SharePointConnector
    filters: FilterCollection
    chosen_sites: tuple[str, ...] | None

    @classmethod
    def of(cls, connector: SharePointConnector, filters: FilterCollection) -> _Scope:
        return cls(connector, filters, _chosen_sites(filters))

    def site_listed(self, site_id: str | None, web_url: str | None) -> bool:
        """Whether site discovery keeps a site it lists, and the site filter passes it."""
        return self.discovered(web_url) and self.synced(site_id)

    def discovered(self, web_url: str | None) -> bool:
        """Whether site discovery keeps a site Graph's site list gives: not a OneDrive or an embedded container."""
        probe = _SiteRef(web_url)
        if self.connector.filters.get("exclude_onedrive_sites") and self.connector._is_personal_site(probe):
            return False
        return not self.connector._is_embedded_container(probe)

    def synced(self, site_id: str | None) -> bool:
        """Whether the sync syncs a discovered site: a valid id the site filter passes. Discovery walks the
        subsites of every discovered site, whether the filter passes it or not."""
        if not site_id or not self.connector._validate_site_id(site_id):
            return False
        return self.connector._pass_site_ids_filters(site_id, self.filters)

    def libraries(self, site: _Site) -> list[_Library]:
        """The site's libraries the sync lists: all but Site Pages and those the library filter leaves out."""
        kept = []
        for library in site.libraries:
            if self.connector._is_site_pages_library(_SiteRef(library.web_url)):
                continue
            if not self.connector._pass_drive_key_filters(
                self.connector._normalize_document_library_url(library.web_url), self.filters
            ):
                continue
            kept.append(library)
        return kept

    def fingerprint(self) -> str:
        parts = []
        for key in (SyncFilterKey.SITE_IDS, SyncFilterKey.DRIVE_IDS):
            entry = self.filters.get(key)
            if entry is None or entry.is_empty() or not isinstance(entry.value, list):
                parts.append("")
                continue
            operator = entry.get_operator()
            parts.append(f"{getattr(operator, 'value', operator)}:{sorted(str(v) for v in entry.value)}")
        return "|".join(parts)


@dataclass(frozen=True)
class _SiteRef:
    """Enough of a Graph site or drive for the connector's URL checks, which read ``web_url``."""

    web_url: str | None


def _chosen_sites(filters: FilterCollection) -> tuple[str, ...] | None:
    entry = filters.get(SyncFilterKey.SITE_IDS)
    if entry is None or entry.is_empty() or not isinstance(entry.value, list):
        return None
    operator = entry.get_operator()
    if getattr(operator, "value", operator) != FilterOperator.IN:
        return None
    return tuple(sorted({value for value in entry.value if isinstance(value, str) and value}))


async def _read_site(connector: SharePointConnector, reads: _Reads, site_id: str) -> _Site | None:
    """A site with the libraries and subsites Graph lists for it, in one read; None when Graph refuses the site or
    does not have it. A site whose subsites the app may not read is read again without them."""
    cached, site = connector._picker_cache.get(f"site|{site_id}")
    if cached:
        return site
    base = f"{GRAPH}/sites/{quote(site_id, safe=',')}?{_SITE_SELECT}&$expand=drives($select=id,name,webUrl)"
    answer, with_subsites = None, True
    for url in (f"{base},sites({_SITE_SELECT})", base):
        try:
            answer = await reads(connector.client.sites.by_site_id(site_id).with_url(url).get)
            break
        except APIError as e:
            expanded = url != base
            if _status(e) not in _SKIPPED and not (expanded and _status(e) == HTTPStatus.BAD_REQUEST):
                raise
            with_subsites = False
            if _status(e) == HTTPStatus.NOT_FOUND:
                break
    if answer is None:
        connector._picker_cache.put(f"site|{site_id}", None)
        return None
    drives = list(getattr(answer, "drives", None) or [])
    if len(drives) >= EXPANDED_CAP:
        drives = await _all_pages(reads, connector.client.sites.by_site_id(site_id).drives,
                                  f"{GRAPH}/sites/{quote(site_id, safe=',')}/drives?$select=id,name,webUrl",
                                  connector._picker_cache)
    subsites: tuple[_SubSite, ...] | None = None
    if with_subsites:
        children = list(getattr(answer, "sites", None) or [])
        if len(children) >= EXPANDED_CAP:
            children = await _all_pages(reads, connector.client.sites.by_site_id(site_id).sites,
                                        f"{GRAPH}/sites/{quote(site_id, safe=',')}/sites?{_SITE_SELECT}",
                                        connector._picker_cache)
        subsites = tuple(sorted(
            (_SubSite(c.id, _site_name(c), getattr(c, "web_url", None) or "") for c in children
             if getattr(c, "id", None)),
            key=lambda sub: sub.site_id,
        ))
    site = _Site(
        site_id=getattr(answer, "id", None) or site_id,
        name=_site_name(answer),
        web_url=getattr(answer, "web_url", None) or "",
        libraries=tuple(sorted(
            (_Library(d.id, getattr(d, "name", None) or "", getattr(d, "web_url", None) or "")
             for d in drives if getattr(d, "id", None)),
            key=lambda library: library.drive_id,
        )),
        subsites=subsites,
    )
    connector._picker_cache.put(f"site|{site_id}", site)
    return site


async def _all_pages(
    reads: _Reads, builder: Any, url: str, cache: PickerCache | None = None,  # noqa: ANN401
) -> list[Any]:
    """Every page of a listing. With ``cache``, a listing is held where it stopped (or whole, once read to its end), so
    the next request goes on from the first unread page instead of reading the listing from its start again."""
    key = f"pages|{url}"
    items: list[Any] = []
    followed: set[str] = set()
    link: str | None = url
    if cache is not None:
        cached, progress = cache.get(key)
        if cached:
            items, followed, link = list(progress[0]), set(progress[1]), progress[2]
    try:
        while link:
            if link in followed:
                raise PickerPagingError()
            page = await reads(builder.with_url(link).get)
            followed.add(link)
            items.extend(getattr(page, "value", None) or [])
            link = getattr(page, "odata_next_link", None)
    except _Stop:
        if cache is not None:
            cache.put(key, (tuple(items), frozenset(followed), link))
        raise
    if cache is not None:
        # Kept whole too: when a later read of the same request is cut short, the next request reuses this listing
        # (no next link, so no Graph call) instead of spending its budget on it again.
        cache.put(key, (tuple(items), frozenset(followed), None))
    return items


def _label(path: str, library: str, site: str) -> str:
    where = " · ".join(part for part in (library, site) if part)
    return f"{path} ({where})" if where else path


def _path_from_url(item_url: str, library_url: str) -> str | None:
    """A folder's path in its library from the two addresses, or None when one is not under the other."""
    item = unquote(urlparse(item_url).path).rstrip("/")
    library = unquote(urlparse(library_url).path).rstrip("/")
    if not library or not item.lower().startswith(f"{library.lower()}/"):
        return None
    return item[len(library) + 1:] or None


# ---- the cursor ------------------------------------------------------------------------------------------------


@dataclass
class _Frame:
    """One level of the walk: what is listed (the tenant's sites, a site's libraries or subsites, a library's or
    a folder's children), the page of that listing, and the last entry of it handled."""

    kind: str  # "t" tenant, "s" site, "d" library (its root folder's children), "f" folder
    ident: str = ""
    page: str | None = None
    after: str | None = None
    after_index: int = -1
    following: str = ""  # the entry after ``after`` on its page then: where to go on if ``after`` is gone since
    seek: bool = False  # ``after`` must be found in the listing before anything is offered
    phase: int = 0  # a site: 0 its libraries, 1 its subsites
    suffix: str = ""  # a library: "library · site" for its folders' labels (kept so a resumed page needs no read)
    site_name: str = ""
    cut: bool = False  # a library: folder levels between it and the first folder frame were left out
    root_site: str = ""  # the tenant: the root site's id, which Graph's site list repeats

    def to_json(self) -> dict[str, Any]:
        fields = (("i", self.ident), ("p", self.page), ("a", self.after), ("n", self.suffix),
                  ("m", self.site_name), ("r", self.root_site), ("y", self.following))
        out: dict[str, Any] = {"k": self.kind, **{key: value for key, value in fields if value}}
        if self.after_index >= 0:
            out["x"] = self.after_index
        if self.seek:
            out["s"] = 1
        if self.phase:
            out["h"] = self.phase
        if self.cut:
            out["c"] = 1
        return out

    @classmethod
    def from_json(cls, data: object) -> _Frame:
        if not isinstance(data, dict):
            raise ValueError("frame")
        kind = data.get("k")
        if kind not in ("t", "s", "d", "f"):
            raise ValueError("kind")
        frame = cls(
            kind=kind,
            ident=_text(data.get("i"), 300),
            page=_text(data.get("p"), 2000) or None,
            after=_text(data.get("a"), 300) or None,
            after_index=_number(data.get("x", -1), -1, 100_000),
            following=_text(data.get("y"), 300),
            seek=data.get("s") == 1,
            phase=_number(data.get("h", 0), 0, 1),
            suffix=_text(data.get("n"), 600),
            site_name=_text(data.get("m"), 400),
            cut=data.get("c") == 1,
            root_site=_text(data.get("r"), 300),
        )
        if kind == "s" and not _SITE_ID.fullmatch(frame.ident):
            raise ValueError("site id")
        if kind in ("d", "f") and not _GRAPH_ID.fullmatch(frame.ident):
            raise ValueError("item id")
        if kind == "t" and frame.ident:
            raise ValueError("tenant id")
        if frame.page is not None and not _graph_link(frame.page):
            raise ValueError("page link")
        return frame


def _text(value: object, longest: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > longest:
        raise ValueError("text")
    return value


def _number(value: object, lowest: int, highest: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lowest <= value <= highest:
        raise ValueError("number")
    return value


def _graph_link(link: str) -> bool:
    """A page link the cursor may carry: only Graph's own, so a cursor can never send the app's token elsewhere."""
    parsed = urlparse(link)
    return parsed.scheme == "https" and parsed.netloc == "graph.microsoft.com" and parsed.path.startswith("/v1.0/") \
        and not parsed.username and not parsed.password


def _encode(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    packed = zlib.compress(raw, 9)
    return CURSOR_PREFIX + base64.urlsafe_b64encode(packed).decode("ascii").rstrip("=")


def _decode(cursor: str) -> dict[str, Any] | None:
    if not cursor.startswith(CURSOR_PREFIX) or len(cursor) > MAX_CURSOR_CHARS:
        return None
    body = cursor[len(CURSOR_PREFIX):]
    try:
        packed = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        inflater = zlib.decompressobj()
        raw = inflater.decompress(packed, _MAX_CURSOR_JSON)
        if inflater.unconsumed_tail or not inflater.eof:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (binascii.Error, zlib.error, UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        # RecursionError: nesting deeper than the decoder goes fits well within the byte limits.
        return None
    if not isinstance(data, dict) or data.get("v") != CURSOR_VERSION:
        return None
    return data


def _query_key(mode: str, words: Iterable[str], limit: int, scope: _Scope) -> str:
    return canonical_digest([mode, list(words), limit, scope.fingerprint()]).removeprefix("sha256:")[:16]


def _restart(connector: SharePointConnector, reason: str) -> None:
    log_event(connector.logger, "sharepoint.folder_options.cursor_restarted", level=logging.WARNING,
              connector_id=connector.connector_id, reason=reason)


# ---- browsing: the walk ----------------------------------------------------------------------------------------


@dataclass
class _Entry:
    ident: str
    kind: str  # "s" site, "d" library, "f" folder
    path: str = ""
    has_children: bool = True
    suffix: str = ""
    site_name: str = ""


@dataclass
class _Listing:
    entries: list[_Entry]
    next_page: str | None = None
    skipped: bool = False  # Graph refused the listing or does not have it: its subtree is passed over
    sorted_by_id: bool = False
    root_site: str = ""


@dataclass
class _Counts:
    sites: int = 0
    libraries: int = 0
    folders: int = 0


class _Walk:
    """The depth-first walk behind a browse page, resumed from and saved to the cursor's stack of frames.

    Folders are offered in pre-order: a folder, then what is under it, then its next sibling. A listing is read
    at most once per request, and the listings the walk will need next (the subfolders, sites and libraries on
    the page in hand) are started ahead, a few at a time, within the page's budget.
    """

    def __init__(self, connector: SharePointConnector, scope: _Scope, reads: _Reads, stack: list[_Frame]) -> None:
        self.connector = connector
        self.scope = scope
        self.reads = reads
        self.stack = stack
        self.options: list[FilterOption] = []
        self.listings: dict[str, asyncio.Future[_Listing]] = {}
        self.skipped = _Counts()
        # Next links followed in this request, per listing: a cached listing answers without yielding, so a link
        # Graph repeats would otherwise spin the walk past its deadline.
        self.followed: set[str] = set()

    # -- listings --

    @staticmethod
    def _key(frame: _Frame, drive_id: str) -> str:
        return f"{frame.kind}|{drive_id}|{frame.ident}|{frame.phase}|{frame.page or ''}"

    def _listing(self, frame: _Frame, drive_id: str = "") -> asyncio.Future[_Listing]:
        key = self._key(frame, drive_id)
        task = self.listings.get(key)
        if task is not None:
            return task
        shared = f"list|{self.scope.fingerprint()}|{key}"
        cached, listing = self.connector._picker_cache.get(shared)
        if cached:
            task = asyncio.get_running_loop().create_future()
            task.set_result(listing)
        else:
            task = spawn_in_request(self._list(replace(frame), drive_id), name="sharepoint-folder-listing")
            task.add_done_callback(lambda done: self._keep(shared, done))
        self.listings[key] = task
        return task

    def _keep(self, shared: str, done: asyncio.Future[_Listing]) -> None:
        if not done.cancelled() and done.exception() is None:
            self.connector._picker_cache.put(shared, done.result())

    def _running(self) -> int:
        return sum(1 for task in self.listings.values() if not task.done())

    def _prefetch(self) -> None:
        """Start the listings the walk will need next, nearest first: what follows the top frame's position on
        its page, then what follows each frame below it. Stops at ``READS_AT_ONCE``
        reads in flight, and while fewer than ``PREFETCH_RESERVE`` calls would be left."""
        for depth in range(len(self.stack) - 1, -1, -1):
            frame = self.stack[depth]
            drive_id = next((f.ident for f in reversed(self.stack[:depth + 1]) if f.kind == "d"), "")
            task = self.listings.get(self._key(frame, drive_id if frame.kind != "s" else ""))
            if task is None or not task.done() or task.cancelled() or task.exception() is not None:
                continue
            listing = task.result()
            start = _start_of(listing, frame)
            for entry in listing.entries[start or 0:] if start is not None else []:
                if entry.kind == "f" and not entry.has_children:
                    continue
                if entry.kind == "f":
                    ahead = [(_Frame("f", entry.ident), drive_id)]
                elif entry.kind == "d":
                    ahead = [(_Frame("d", entry.ident), entry.ident)]
                else:
                    ahead = [(_Frame("s", entry.ident), "")]
                if not all(self._start(f, d) for f, d in ahead):
                    return

    def _start(self, frame: _Frame, drive_id: str) -> bool:
        """Start a listing ahead of need; False when no more may start now."""
        if self._key(frame, drive_id) in self.listings:
            return True
        running = self._running()
        if running >= READS_AT_ONCE or self.reads.budget.calls_left - running <= PREFETCH_RESERVE:
            return False
        self._listing(frame, drive_id)
        return True

    async def close(self) -> None:
        await _settle(self.listings.values())

    async def _list(self, frame: _Frame, drive_id: str) -> _Listing:
        if frame.kind == "t":
            return await self._list_tenant(frame)
        if frame.kind == "s":
            return await self._list_site(frame)
        return await self._list_children(frame, drive_id)

    async def _list_tenant(self, frame: _Frame) -> _Listing:
        connector = self.connector
        if self.scope.chosen_sites is not None:
            return _Listing([_Entry(site_id, "s") for site_id in self.scope.chosen_sites], sorted_by_id=True)
        first = f"{GRAPH}/sites?{_SITE_SELECT}"
        if frame.page is None:
            # Site discovery starts at the root site; Graph's site list follows and repeats it.
            try:
                root = await self.reads(connector.client.sites.by_site_id("root").with_url(
                    f"{GRAPH}/sites/root?{_SITE_SELECT}").get)
            except APIError as e:
                # As site discovery does, a root site Graph refuses or lacks still leaves the site list to read; a
                # refusal of the site list itself is raised below.
                if _status(e) not in _SKIPPED:
                    raise
                return _Listing([], next_page=first)
            root_id = getattr(root, "id", None) or ""
            return _Listing([_Entry(root_id, "s", site_name=_site_name(root))], next_page=first, root_site=root_id)
        # A refusal of the tenant's site list is the app's permissions as a whole: it is raised, not skipped.
        answer = await self.reads(connector.client.sites.with_url(frame.page).get)
        return _Listing([
            _Entry(site.id, "s", site_name=_site_name(site))
            for site in getattr(answer, "value", None) or []
            if getattr(site, "id", None) and site.id != frame.root_site
            and self.scope.discovered(getattr(site, "web_url", None))
        ], next_page=getattr(answer, "odata_next_link", None))

    async def _list_site(self, frame: _Frame) -> _Listing:
        connector = self.connector
        if frame.phase == 0:
            if self.scope.chosen_sites is None and not self.scope.synced(frame.ident):
                return _Listing([])  # not synced, but its subsites are discovered all the same
            site = await _read_site(connector, self.reads, frame.ident)
            if site is None or (self.scope.chosen_sites is not None and not (
                    site.site_id == frame.ident and self.scope.site_listed(site.site_id, site.web_url))):
                return _Listing([], skipped=True)
            name = site.name or frame.site_name
            return _Listing([
                _Entry(library.drive_id, "d", suffix=" · ".join(p for p in (library.name, name) if p))
                for library in self.scope.libraries(site)
            ], sorted_by_id=True)
        # Under a site filter of In, discovery keeps only the chosen sites, subsites included by their own ids.
        if self.scope.chosen_sites is not None or not connector.enable_subsite_discovery:
            return _Listing([])
        site = await _read_site(connector, self.reads, frame.ident)
        if site is not None and site.subsites is not None:
            return _Listing([_Entry(sub.site_id, "s", site_name=sub.name) for sub in site.subsites],
                            sorted_by_id=True)
        url = frame.page or f"{GRAPH}/sites/{quote(frame.ident, safe=',')}/sites?{_SITE_SELECT}"
        try:
            answer = await self.reads(connector.client.sites.by_site_id(frame.ident).sites.with_url(url).get)
        except APIError as e:
            if _status(e) not in _SKIPPED:
                raise
            return _Listing([], skipped=True)
        return _Listing([
            _Entry(site.id, "s", site_name=_site_name(site)) for site in getattr(answer, "value", None) or []
            if getattr(site, "id", None)
        ], next_page=getattr(answer, "odata_next_link", None))

    async def _list_children(self, frame: _Frame, drive_id: str) -> _Listing:
        item = "root" if frame.kind == "d" else frame.ident
        url = frame.page or (
            f"{GRAPH}/drives/{quote(drive_id)}/items/{quote(item)}/children?{_CHILD_SELECT}&$top={CHILDREN_PAGE}"
        )
        builder = self.connector.client.drives.by_drive_id(drive_id).items.by_drive_item_id(item).children
        try:
            answer = await self.reads(builder.with_url(url).get)
        except APIError as e:
            if _status(e) not in _SKIPPED:
                raise
            return _Listing([], skipped=True)
        entries = []
        for child in getattr(answer, "value", None) or []:
            facet = getattr(child, "folder", None)
            # A shortcut to a folder elsewhere (remoteItem) is not a folder of this library.
            if facet is None or getattr(child, "remote_item", None) is not None or not getattr(child, "id", None):
                continue
            count = getattr(facet, "child_count", None)
            entries.append(_Entry(
                child.id, "f", path=path_in_library(child) or getattr(child, "name", None) or child.id,
                has_children=count is None or count > 0,
            ))
        return _Listing(entries, next_page=getattr(answer, "odata_next_link", None))

    def _drive_id(self) -> str:
        library = self._library()
        return library.ident if library is not None else ""

    def _library(self) -> _Frame | None:
        return next((frame for frame in reversed(self.stack) if frame.kind == "d"), None)

    # -- the walk --

    async def run(self, limit: int) -> None:
        """Offer up to ``limit`` folders from where the stack says, into ``options``, leaving the stack where the
        next page starts. A failure or a spent budget raises with the stack at the frame that could not go on."""
        while self.stack and len(self.options) < limit:
            frame = self.stack[-1]
            listing = await self._listing(frame, frame.ident if frame.kind == "d" else self._drive_id())
            if listing.root_site:
                frame.root_site = listing.root_site
            if listing.skipped:
                self._count_skip(frame)
                await self._pop()
                continue
            start = _start_of(listing, frame)
            if start is None:  # what the frame was after is not on this page: look on the next
                if not self._next_page(frame, listing):
                    await self._pop()
                continue
            self._prefetch()
            if not self._take(frame, listing, start, limit) and not self._next_page(frame, listing):
                await self._done(frame)

    def _take(self, frame: _Frame, listing: _Listing, start: int, limit: int) -> bool:
        """Go through the page from ``start``: True when the walk moved (down a level, or the page filled)."""
        for index in range(start, len(listing.entries)):
            entry = listing.entries[index]
            following = listing.entries[index + 1].ident if index + 1 < len(listing.entries) else ""
            frame.after, frame.after_index, frame.following, frame.seek = entry.ident, index, following, False
            if entry.kind == "s":
                self.stack.append(_Frame("s", entry.ident, site_name=entry.site_name))
                return True
            if entry.kind == "d":
                self.stack.append(_Frame("d", entry.ident, suffix=entry.suffix))
                return True
            library = self._library()
            suffix = library.suffix if library is not None else ""
            self.options.append(FilterOption(
                id=folder_value(self._drive_id(), entry.ident),
                label=f"{entry.path} ({suffix})" if suffix else entry.path,
            ))
            if entry.has_children:
                self.stack.append(_Frame("f", entry.ident))
                return True
            if len(self.options) >= limit:
                return True
        return False

    def _next_page(self, frame: _Frame, listing: _Listing) -> bool:
        if not listing.next_page or not _graph_link(listing.next_page):
            return False
        followed = f"{frame.kind}|{frame.ident}|{frame.phase}|{listing.next_page}"
        if listing.next_page == frame.page or followed in self.followed:
            raise PickerPagingError()
        self.followed.add(followed)
        frame.page, frame.after_index = listing.next_page, -1
        if not frame.seek:
            # A frame still seeking keeps what it looks for: clearing it restarted the listing at its first entry
            # on the next page, so a deep tree whose folder sat past the first page was walked again for ever.
            frame.after = None
        return True

    async def _done(self, frame: _Frame) -> None:
        if frame.kind == "s" and frame.phase == 0:
            frame.phase, frame.page, frame.after, frame.after_index, frame.seek = 1, None, None, -1, False
            return
        await self._pop()

    def _count_skip(self, frame: _Frame) -> None:
        if frame.kind == "s":
            self.skipped.sites += 1
        elif frame.kind == "d":
            self.skipped.libraries += 1
        elif frame.kind == "f":
            self.skipped.folders += 1

    async def _pop(self) -> None:
        """Leave the top frame. A folder frame whose parent level was left out of the cursor finds it again by
        reading the folder: the parent goes back on the stack, looking for this folder before offering more.
        The read comes first, so a failed one leaves the stack as it was."""
        done = self.stack[-1]
        below = self.stack[-2] if len(self.stack) > 1 else None
        if done.kind != "f" or below is None or below.kind != "d" or not below.cut:
            self.stack.pop()
            return
        try:
            item = await self.reads(
                self.connector.client.drives.by_drive_id(below.ident).items.by_drive_item_id(done.ident).with_url(
                    f"{GRAPH}/drives/{quote(below.ident)}/items/{quote(done.ident)}?$select=id,parentReference"
                ).get
            )
        except APIError as e:
            if _status(e) not in _NO_WAY_UP:
                raise
            # The folder is gone or refused, and with it the way back up. The library frame still holds the
            # top-level folder the walk went down into: go on after it, so the library's later folders are offered
            # and nothing before them again. What is left under that top-level folder is passed over.
            self.skipped.folders += 1
            self.stack.pop()
            if below.after is None:
                self.stack.pop()
                return
            below.cut, below.seek = False, False
            return
        self.stack.pop()
        reference = getattr(item, "parent_reference", None)
        parent_id = getattr(reference, "id", None)
        if (getattr(reference, "path", None) or "").rstrip("/").endswith("root:") or not parent_id:
            below.cut, below.page, below.after, below.after_index, below.seek = False, None, done.ident, -1, True
            return
        self.stack.append(_Frame("f", parent_id, after=done.ident, seek=True))


def _site_name(site: object) -> str:
    return getattr(site, "display_name", None) or getattr(site, "name", None) or ""


def _start_of(listing: _Listing, frame: _Frame) -> int | None:
    """Where in this page of the listing the frame goes on; None when what it was after is not on the page."""
    if frame.after is None:
        return 0
    if listing.sorted_by_id:
        return next((i for i, e in enumerate(listing.entries) if e.ident > frame.after), len(listing.entries))
    for index, entry in enumerate(listing.entries):
        if entry.ident == frame.after:
            return index + 1
    if frame.seek:
        return None
    # Gone or moved since the last page: go on from the entry that followed it, or from where it was.
    if not frame.following:
        return len(listing.entries) if frame.after_index >= 0 else 0
    for index, entry in enumerate(listing.entries):
        if entry.ident == frame.following:
            return index
    return min(max(frame.after_index, 0), len(listing.entries))


def _trim(stack: list[_Frame]) -> list[_Frame]:
    """The stack as the cursor keeps it: at most ``CURSOR_FOLDER_LEVELS`` folder levels, the deepest ones."""
    out = [replace(frame) for frame in stack]
    for index, frame in enumerate(out):
        if frame.kind != "d":
            continue
        folders = out[index + 1:]
        if len(folders) > CURSOR_FOLDER_LEVELS:
            out = [*out[:index + 1], *folders[-CURSOR_FOLDER_LEVELS:]]
            out[index].cut = True
        break
    return out


def _encode_stack(key: str, stack: list[_Frame]) -> str:
    frames = _trim(stack)
    cursor = _encode({"v": CURSOR_VERSION, "m": "b", "k": key, "st": [f.to_json() for f in frames]})
    while len(cursor) > CURSOR_TARGET_CHARS:
        library = next((i for i, f in enumerate(frames) if f.kind == "d"), None)
        if library is None or len(frames) - library <= 2:
            break
        del frames[library + 1]
        frames[library].cut = True
        cursor = _encode({"v": CURSOR_VERSION, "m": "b", "k": key, "st": [f.to_json() for f in frames]})
    return cursor


def _decode_stack(data: dict[str, Any], key: str) -> list[_Frame] | None:
    if data.get("m") != "b" or data.get("k") != key:
        return None
    raw = data.get("st")
    if not isinstance(raw, list) or not raw or len(raw) > 64:
        return None
    try:
        stack = [_Frame.from_json(item) for item in raw]
    except ValueError:
        return None
    if stack[0].kind != "t" or any(f.kind == "t" for f in stack[1:]):
        return None
    libraries = [i for i, f in enumerate(stack) if f.kind == "d"]
    if len(libraries) > 1:
        return None
    for index, frame in enumerate(stack[1:], start=1):
        if frame.kind == "s" and stack[index - 1].kind not in ("t", "s"):
            return None
        if frame.kind == "d" and stack[index - 1].kind != "s":
            return None
        if frame.kind == "f" and (not libraries or index < libraries[0]):
            return None
    drive_id = stack[libraries[0]].ident if libraries else ""
    if any(frame.page is not None and not _page_of(frame, drive_id) for frame in stack):
        return None
    return stack


async def _in_scope(connector: SharePointConnector, scope: _Scope, reads: _Reads, stack: list[_Frame]) -> bool:
    """Whether a restored stack's sites and library are ones the walk itself would have gone into under the scope
    now: checked before the walk reads any listing, as the cursor's frames come from the client. Only the stack's
    sites are read (most from the cache), never a library's or a folder's children."""
    frames = [frame for frame in stack if frame.kind == "s"]
    library = next((frame for frame in stack if frame.kind == "d"), None)
    if not frames:
        return True
    if scope.chosen_sites is not None and (len(frames) > 1 or frames[0].ident not in scope.chosen_sites):
        return False  # under a site filter of In the walk goes into the chosen sites only, never their subsites
    sites = await _all_of((_read_site(connector, reads, frame.ident) for frame in frames), "sharepoint-folder-site")
    for index, (frame, site) in enumerate(zip(frames, sites)):
        if site is None:
            # A site Graph refuses or lacks is passed over by the walk; nothing may sit under it.
            if index < len(frames) - 1 or library is not None:
                return False
            continue
        if site.site_id != frame.ident:
            return False
        if index == 0 and scope.chosen_sites is None and not scope.discovered(site.web_url):
            return False
        parent = sites[index - 1] if index else None
        if parent is None:
            continue
        if not connector.enable_subsite_discovery:
            return False
        if parent.subsites is not None:
            if frame.ident not in {sub.site_id for sub in parent.subsites}:
                return False
        elif not await _listed_subsite(connector, reads, frames[index - 1], frame.ident):
            return False
    if library is None:
        return True
    site = sites[-1]
    return site is not None and scope.site_listed(site.site_id, site.web_url) \
        and any(lib.drive_id == library.ident for lib in scope.libraries(site))


async def _listed_subsite(connector: SharePointConnector, reads: _Reads, parent: _Frame, site_id: str) -> bool:
    """Whether the page of the parent's own subsite listing the walk was on lists the site, as the walk checks it
    when the parent's read could not expand its subsites. A listing Graph refuses or lacks lists nothing."""
    if parent.after != site_id:
        return False
    url = parent.page or f"{GRAPH}/sites/{quote(parent.ident, safe=',')}/sites?{_SITE_SELECT}"
    try:
        answer = await reads(connector.client.sites.by_site_id(parent.ident).sites.with_url(url).get)
    except APIError as e:
        if _status(e) not in _SKIPPED:
            raise
        return False
    return any(getattr(site, "id", None) == site_id for site in getattr(answer, "value", None) or [])


def _page_of(frame: _Frame, drive_id: str) -> bool:
    """Whether a frame's page link continues that frame's own listing (Graph's next links repeat the listing's path,
    unescaped), so a forged cursor cannot list another library or path."""
    path = unquote(urlparse(frame.page or "").path)
    if frame.kind == "t":
        return path == "/v1.0/sites"
    if frame.kind == "s":
        return path == f"/v1.0/sites/{frame.ident}/sites"
    item = "root" if frame.kind == "d" else frame.ident
    return path == f"/v1.0/drives/{drive_id}/items/{item}/children"


# ---- searching by name -----------------------------------------------------------------------------------------


def search_words(text: str) -> list[str]:
    """The words of the search text a folder's name must each have a word starting with (KQL operators and
    quotes cannot get in: only letters, digits and underscores are kept)."""
    return _WORD.findall(text)[:SEARCH_WORDS]


def search_query(words: list[str]) -> str:
    return " AND ".join([*(f"filename:{word}*" for word in words), _FOLDER_KQL])


def _hits(result: object) -> tuple[list[dict[str, Any]], bool]:
    data = getattr(result, "additional_data", None) or {}
    hits: list[dict[str, Any]] = []
    more = False
    for answer in data.get("value", []) or []:
        for container in (answer or {}).get("hitsContainers", []) or []:
            more |= bool(container.get("moreResultsAvailable"))
            hits.extend(hit for hit in container.get("hits", []) or [] if isinstance(hit, dict))
    return hits, more


async def _search(
    connector: SharePointConnector, scope: _Scope, reads: _Reads, page: int, limit: int, text: str,
    cursor: str | None,
) -> FilterOptionsResponse:
    words = search_words(text)
    if not words:
        return FilterOptionsResponse(success=True, options=[], page=max(page, 1), limit=limit, has_more=False)
    key = _query_key("q", words, limit, scope)
    offset = 0
    if cursor and cursor.strip():
        data = _decode(cursor.strip())
        if data is not None and data.get("m") == "q" and data.get("k") == key \
                and isinstance(data.get("f"), int) and not isinstance(data.get("f"), bool) and data["f"] >= 0:
            offset = data["f"]
        else:
            _restart(connector, "invalid" if data is None else "changed")
    query = search_query(words)
    started = _now()
    options: list[FilterOption] = []
    seen: set[str] = set()
    skipped = _Counts()
    more = True
    start_offset = offset
    stopped: BaseException | None = None
    try:
        for _ in range(SEARCH_CALLS):
            result = await reads(lambda config, at=offset: connector.msgraph_client.search_query(
                entity_types=["driveItem"], query=query, limit=SEARCH_BATCH, region=connector.tenant_region,
                from_offset=at, sort_properties=_SEARCH_SORT, fields=_SEARCH_FIELDS,
                request_options=config.options,
            ))
            hits, more = _hits(result)
            # Each hit is decided as soon as its site is read, in order; the offset moves past decided hits only,
            # so a page that runs out of calls part way through a batch resumes at the first undecided hit.
            sites: dict[str, asyncio.Future[_Site | None]] = {}
            try:
                for index, hit in enumerate(hits):
                    site_id = _hit_site(hit)
                    _site_reads(connector, reads, hits[index:], sites)
                    try:
                        site = await sites[site_id] if site_id in sites else None
                    except (_Stop, PickerThrottled, APIError, SharePointUnreachable) as e:
                        offset += index
                        stopped = e
                        break
                    option = _hit_option(scope, site, hit, skipped)
                    if option is not None and option.id not in seen:
                        seen.add(option.id)
                        options.append(option)
                    if len(options) >= limit:
                        offset += index + 1
                        more = more or index + 1 < len(hits)
                        break
                else:
                    offset += len(hits)
                    if not hits:
                        more = False
            finally:
                await _settle(sites.values())
            if stopped is not None or len(options) >= limit or not more:
                break
    except (_Stop, PickerThrottled, APIError, SharePointUnreachable) as e:
        stopped = e
    if stopped is not None:
        _raise_unless_found(stopped, found=bool(options), moved=offset != start_offset)
        more = True
        if not isinstance(stopped, _Stop):
            error_class.log_failure(connector.logger, "sharepoint.folder_options.cut_short", stopped,
                                    level=logging.WARNING, include_error_text=False,
                                    connector_id=connector.connector_id, options=len(options))
    out = _encode({"v": CURSOR_VERSION, "m": "q", "k": key, "f": offset}) if more else None
    _log_page(connector, "search", options, reads, skipped, started, has_more=more)
    return FilterOptionsResponse(success=True, options=options, page=max(page, 1), limit=limit, has_more=more, cursor=out)


def _hit_site(hit: dict[str, Any]) -> str | None:
    reference = (hit.get("resource") or {}).get("parentReference") or {}
    site_id = reference.get("siteId")
    return site_id if isinstance(site_id, str) and _SITE_ID.fullmatch(site_id) else None


def _site_reads(
    connector: SharePointConnector, reads: _Reads, hits: list[dict[str, Any]],
    started: dict[str, asyncio.Future[_Site | None]],
) -> None:
    """Start the reads of the sites of ``hits`` (the first is the hit being decided), each once and in the order of
    the hits. The first hit's site is always read; a later one's is read ahead only while fewer than
    ``READS_AT_ONCE`` are in flight and the calls left cover two for each read in flight (its read, and its read
    again without subsites) with ``PREFETCH_RESERVE`` to spare. A site read charges its call before it waits for a
    slot, so reads started ahead could otherwise spend the call the first hit's second read needs. Cached sites
    cost no call and always start."""
    for position, hit in enumerate(hits):
        site_id = _hit_site(hit)
        if site_id is None or site_id in started:
            continue
        cached = connector._picker_cache.get(f"site|{site_id}")[0]
        if position and not cached:
            running = sum(1 for task in started.values() if not task.done())
            if running >= READS_AT_ONCE or reads.budget.calls_left - 2 * running <= PREFETCH_RESERVE:
                return
        started[site_id] = spawn_in_request(_read_site(connector, reads, site_id), name="sharepoint-folder-site")


def _hit_option(scope: _Scope, site: _Site | None, hit: dict[str, Any], skipped: _Counts) -> FilterOption | None:
    """The option for a search hit, when the walk would offer that folder: its site is one discovery keeps and
    the site filter passes, and its library is one the sync lists."""
    resource = hit.get("resource") or {}
    reference = resource.get("parentReference") or {}
    item_id, drive_id, site_id = resource.get("id"), reference.get("driveId"), reference.get("siteId")
    if not all(isinstance(v, str) and v for v in (item_id, drive_id, site_id)):
        return None
    if site is None:
        skipped.sites += 1
        return None
    if not scope.site_listed(site.site_id, site.web_url):
        return None
    library = next((lib for lib in scope.libraries(site) if lib.drive_id == drive_id), None)
    if library is None:  # Site Assets and the other libraries the sync never lists, or one the filter leaves out
        return None
    name = resource.get("name") or item_id
    path = _path_from_url(str(resource.get("webUrl") or ""), library.web_url) or name
    return FilterOption(id=folder_value(drive_id, item_id), label=_label(path, library.name, site.name))


# ---- typed values and saved values -----------------------------------------------------------------------------


async def _typed_options(
    connector: SharePointConnector, scope: _Scope, reads: _Reads, text: str,
) -> list[FilterOption] | None:
    """The folder a typed ID or link names, as the only option ([] when it names none the sync reaches); None for
    other text. Read directly, as search indexing lags behind a new folder."""
    parsed = parse_folder_value(text)
    if parsed is not None:
        item = await _read_folder(connector, reads, *parsed)
        option = await _option_of(connector, scope, reads, item, parsed[0], reachable_only=True)
        return [option] if option is not None else []
    if not text.lower().startswith(("http://", "https://")):
        return None
    link = link_path(text)
    drive_id, relative = await connector._library_of_link(link) if link is not None else (None, "")
    if drive_id is None:
        # A link to no library the connector stores, or a sharing link, which names no path.
        return []
    url = f"{GRAPH}/drives/{quote(drive_id)}/root:/{quote(relative)}"
    try:
        item = await reads(connector.client.drives.by_drive_id(drive_id).items.by_drive_item_id("root")
                           .with_url(url).get)
    except APIError as e:
        if _status(e) in _NO_SUCH_ITEM:
            return []
        raise
    option = await _option_of(connector, scope, reads, item, drive_id, reachable_only=True)
    return [option] if option is not None else []


async def _read_folder(connector: SharePointConnector, reads: _Reads, drive_id: str, item_id: str) -> Any | None:  # noqa: ANN401
    """One item read at the source; None when Graph has no such item (or the text is no id at all)."""
    url = f"{GRAPH}/drives/{quote(drive_id)}/items/{quote(item_id)}"
    try:
        return await reads(connector.client.drives.by_drive_id(drive_id).items.by_drive_item_id(item_id)
                           .with_url(url).get)
    except APIError as e:
        if _status(e) in _NO_SUCH_ITEM:
            return None
        raise


async def _option_of(
    connector: SharePointConnector, scope: _Scope, reads: _Reads, item: Any, drive_id: str,  # noqa: ANN401
    *, reachable_only: bool,
) -> FilterOption | None:
    """The option for a folder read at the source, as Graph names it; None when it is not a folder of a library,
    or (``reachable_only``) it is a shortcut to a folder elsewhere, which browsing never offers, or its site or
    library is not one the sync reaches. A saved shortcut is still labelled, so it can be found and removed."""
    if item is None or getattr(item, "folder", None) is None or getattr(item, "root", None) is not None:
        return None
    if reachable_only and getattr(item, "remote_item", None) is not None:
        return None
    reference = getattr(item, "parent_reference", None)
    drive_id = getattr(reference, "drive_id", None) or drive_id
    item_id = getattr(item, "id", None)
    if not item_id:
        return None
    path = path_in_library(item) or getattr(item, "name", None) or item_id
    site_id = getattr(reference, "site_id", None)
    site = await _read_site(connector, reads, site_id) if isinstance(site_id, str) and site_id else None
    library = next((lib for lib in site.libraries if lib.drive_id == drive_id), None) if site else None
    if reachable_only and (site is None or library is None or not scope.site_listed(site.site_id, site.web_url)
                           or library not in scope.libraries(site)):
        return None
    return FilterOption(id=folder_value(drive_id, item_id),
                        label=_label(path, library.name if library else "", site.name if site else ""))


async def folder_labels(connector: SharePointConnector, values: list[str]) -> list[FilterOption]:
    """Labels of saved folder values, read now. A value naming no folder any more is left out (the route lists it
    as missing); one the app may not read is labelled so; an outage raises."""
    reads = _Reads(connector, _Budget.start(LABEL_SECONDS, 3 * len(values) + 10))
    scope = _Scope.of(connector, FilterCollection())

    async def label(value: str) -> FilterOption | None:
        parsed = parse_folder_value(value)
        if parsed is None:
            return None
        try:
            item = await _read_folder(connector, reads, *parsed)
        except APIError as e:
            if _status(e) == HTTPStatus.FORBIDDEN:
                return FilterOption(id=value, label=f"{value} (no access)")
            raise
        option = await _option_of(connector, scope, reads, item, parsed[0], reachable_only=False)
        return None if option is None else FilterOption(id=value, label=option.label)

    try:
        found = await _all_of((label(v) for v in values if isinstance(v, str) and v.strip()),
                              "sharepoint-folder-label")
    except _Stop as e:
        raise TimeoutError("SharePoint Online did not answer in time") from e
    return [option for option in found if option is not None]


# ---- the entry point -------------------------------------------------------------------------------------------


async def folder_options(
    connector: SharePointConnector, filters: FilterCollection, page: int, limit: int, search: str | None,
    cursor: str | None,
) -> FilterOptionsResponse:
    """One page of the folder filter's options (see the module docstring). ``filters`` are the saved sync filters."""
    limit = max(1, min(limit, 100))
    text = (search or "").strip()
    scope = _Scope.of(connector, filters)
    reads = _Reads(connector, _Budget.start(PAGE_SECONDS, PAGE_GRAPH_CALLS))
    try:
        typed = await _typed_options(connector, scope, reads, text)
    except _Stop as e:
        raise TimeoutError("SharePoint Online did not answer in time") from e
    if typed is not None:
        return FilterOptionsResponse(success=True, options=typed, page=1, limit=limit, has_more=False)
    if text:
        return await _search(connector, scope, reads, page, limit, text, cursor)
    return await _browse(connector, scope, reads, page, limit, cursor)


async def _browse(
    connector: SharePointConnector, scope: _Scope, reads: _Reads, page: int, limit: int, cursor: str | None,
) -> FilterOptionsResponse:
    key = _query_key("b", [], limit, scope)
    stack: list[_Frame] | None = None
    if cursor and cursor.strip():
        data = _decode(cursor.strip())
        stack = _decode_stack(data, key) if data is not None else None
        if stack is None:
            _restart(connector, "invalid" if data is None else "changed")
    started = _now()
    try:
        if stack is not None and not await _in_scope(connector, scope, reads, stack):
            _restart(connector, "out_of_scope")
            stack = None
    except _Stop as e:
        raise TimeoutError("SharePoint Online did not answer in time") from e
    stack = stack or [_Frame("t")]
    start = _encode_stack(key, stack)
    walk = _Walk(connector, scope, reads, stack)
    stopped: BaseException | None = None
    try:
        await walk.run(limit)
    except (_Stop, PickerThrottled, APIError, SharePointUnreachable) as e:
        stopped = e
    finally:
        await walk.close()
    has_more = bool(walk.stack)
    out = _encode_stack(key, walk.stack) if has_more else None
    if stopped is not None:
        _raise_unless_found(stopped, found=bool(walk.options), moved=out != start)
        if not isinstance(stopped, _Stop):
            error_class.log_failure(connector.logger, "sharepoint.folder_options.cut_short", stopped,
                                    level=logging.WARNING, include_error_text=False,
                                    connector_id=connector.connector_id, options=len(walk.options))
    _log_page(connector, "browse", walk.options, reads, walk.skipped, started, has_more=has_more)
    return FilterOptionsResponse(
        success=True, options=walk.options, page=max(page, 1), limit=limit, has_more=has_more, cursor=out,
    )


def _raise_unless_found(stopped: BaseException, *, found: bool, moved: bool) -> None:
    """A page stopped part way answers what it found. One that found nothing answers the failure that stopped it
    (never an empty list for an outage or a throttle); only a spent budget after some steps answers an empty page,
    whose cursor has moved on."""
    if found:
        return
    if not isinstance(stopped, _Stop):
        raise stopped
    if not moved:
        raise TimeoutError("SharePoint Online did not answer in time") from stopped


def _log_page(
    connector: SharePointConnector, mode: str, options: list[FilterOption], reads: _Reads, skipped: _Counts,
    started: float, *, has_more: bool,
) -> None:
    any_skipped = skipped.sites or skipped.libraries or skipped.folders
    log_event(connector.logger, "sharepoint.folder_options.page", level=logging.INFO if any_skipped else logging.DEBUG,
              connector_id=connector.connector_id, mode=mode, options=len(options), has_more=has_more,
              graph_calls=reads.calls, duration_ms=int((_now() - started) * 1000),
              skipped_sites=skipped.sites, skipped_libraries=skipped.libraries, skipped_folders=skipped.folders)
