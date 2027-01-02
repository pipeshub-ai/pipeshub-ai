"""Which version of a SharePoint file or page the connector reads, checked against simulated item histories.

A second, independent fake of SharePoint (beside ``test_sharepoint_draft_visibility.py``):
- Microsoft Graph is the real msgraph SDK (GraphServiceClient + kiota default middleware, redirect handler
  included) over an ``httpx.MockTransport``: requests are real HTTP paths, paging is ``@odata.nextLink``, and the
  version download is a real ``302`` that the redirect middleware would follow unless told not to.
- SharePoint REST honours ``$select``/``$expand``: ``ParentList`` fields are returned only when selected and expanded.
  An item's versions come in pages (``__next``), and ``IsCurrentVersion`` is true for its newest version and for the
  one that is published now, as a real SharePoint answers.
- Item histories are simulated (save / publish / submit / approve / reject / take back / settings changes) and the
  oracle is the reader rule, written apart from ``draft_visibility.py``: a reader sees the current version when the
  library shows drafts to readers or has no drafting at all; otherwise the version that is published now; otherwise
  nothing. The older major versions in the history of an item that was taken back are not published any more.

``SHAREPOINT_DRAFT_SEED`` picks the generated worlds and ``SHAREPOINT_DRAFT_WORLDS`` how many.
"""

from __future__ import annotations

import json
import logging
import os
import random
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import httpx
import pytest
from aiolimiter import AsyncLimiter
from fastapi import HTTPException
from kiota_abstractions.authentication import AnonymousAuthenticationProvider
from msgraph import GraphRequestAdapter, GraphServiceClient
from msgraph_core import GraphClientFactory

from app.connectors.sources.microsoft.common.msgraph_client import MSGraphClient
from app.connectors.sources.microsoft.sharepoint_online import (
    connector as connector_module,
)
from app.connectors.sources.microsoft.sharepoint_online.draft_visibility import (
    settings_digest,
)
from app.models.entities import RecordType

_REAL_ASYNC_CLIENT = httpx.AsyncClient  # captured before any test patches it
SEED = int(os.environ.get("SHAREPOINT_DRAFT_SEED", "92122201"))
_texts = random.Random(SEED)  # its own: the shared one keeps its state for the tests after these
WORLDS = int(os.environ.get("SHAREPOINT_DRAFT_WORLDS", "300"))
HOST = "fabrikam.sharepoint.com"
SITE = f"https://{HOST}/sites/legal"
GRAPH = "https://graph.microsoft.com/v1.0"
DRIVE, ITEM, SITE_ID = "drive-legal", "01ITEMLEGAL", "site-legal"
UID = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
READER, AUTHOR, APPROVER = 0, 1, 2
APPROVED, REJECTED, PENDING, DRAFT = 0, 1, 2, 3


@dataclass
class Version:
    label: str
    text: str
    published: bool  # a major version (approved when the library approves)


@dataclass
class Library:
    minor: bool
    approval: bool
    visibility: int


@dataclass
class Item:
    lib: Library
    history: list[Version] = field(default_factory=list)  # oldest first; last is current
    live: Version | None = None  # the version that is published now
    status: int = APPROVED
    major: int = 0
    minor: int = 0
    n: int = 0

    def _text(self, kind: str) -> str:
        self.n += 1
        return f"T{kind}{self.n}x{_texts.getrandbits(32):08x}"

    @property
    def current(self) -> Version:
        return self.history[-1]

    # --- what people do in SharePoint
    def save(self) -> None:
        lib = self.lib
        if not lib.minor and not lib.approval:
            self.major += 1
            self.minor = 0
            self.live = Version(f"{self.major}.0", self._text("pub"), True)
            self.history.append(self.live)
            self.status = APPROVED
        elif lib.minor:
            self.minor += 1
            self.history.append(Version(f"{self.major}.{self.minor}", self._text("draft"), False))
            self.status = DRAFT if lib.approval else APPROVED
        else:  # approval, no minor versions: a save waits for approval under the next whole number
            self.major += 1
            self.history.append(Version(f"{self.major}.0", self._text("pending"), False))
            self.status = PENDING

    def publish(self) -> None:
        """Publish (minor library) or submit for approval (approval library)."""
        if not self.history or self.current.published:
            return
        if self.lib.approval:
            self.status = PENDING
        elif self.lib.minor:
            self._make_major()

    def approve(self) -> None:
        if self.lib.approval and self.history and self.status == PENDING:
            self._make_major()

    def reject(self) -> None:
        if self.lib.approval and self.history and self.status == PENDING:
            self.status = REJECTED

    def unpublish(self) -> None:
        """2.0 becomes 1.1, a draft; 1.0 stays in the history, and is not published again."""
        if not (self.lib.minor and self.history and self.current.published):
            return
        text, self.live = self.history.pop().text, None
        self.major -= 1
        self.minor = max((int(v.label.split(".")[1]) for v in self.history if v.label.startswith(f"{self.major}.")), default=0) + 1
        self.history.append(Version(f"{self.major}.{self.minor}", text, False))
        self.status = DRAFT if self.lib.approval else APPROVED

    def _make_major(self) -> None:
        cur = self.history.pop()
        if not cur.label.endswith(".0"):  # what waited under a whole number keeps it
            self.major += 1
        self.minor = 0
        self.live = Version(f"{self.major}.0", cur.text, True)
        self.history.append(self.live)
        self.status = APPROVED

    # --- the oracle: what a reader sees
    def shown_text(self) -> str | None:
        if not self.history:
            return None
        lib = self.lib
        if lib.visibility == READER or (not lib.minor and not lib.approval):
            return self.current.text
        return self.live.text if self.live else None


def generate(rng: random.Random) -> Item:
    lib = Library(minor=rng.random() < 0.7, approval=rng.random() < 0.4, visibility=rng.choice([READER, AUTHOR, APPROVER]))
    item = Item(lib)
    item.save()
    for _ in range(rng.randint(0, 14)):
        op = rng.random()
        if op < 0.45:
            item.save()
        elif op < 0.65:
            item.publish()
        elif op < 0.8:
            item.approve()
        elif op < 0.83:
            item.reject()
        elif op < 0.87:
            item.unpublish()
        elif op < 0.9:
            lib.visibility = rng.choice([READER, AUTHOR, APPROVER])
        elif op < 0.95 and item.current.published:
            # Enabling approval marks what exists approved; switching it off leaves labels as they are.
            lib.approval = not lib.approval
            item.status = APPROVED
        elif item.current.published:
            lib.minor = not lib.minor
    return item


# ---------------------------------------------------------------- the fake source
@dataclass
class Faults:
    rest_item: int | str | None = None  # status code or "timeout"
    rest_versions: int | str | None = None
    graph_content: int | str | None = None  # also "no-location", "200"
    graph_drive: int | str | None = None
    wire: dict = field(default_factory=dict)  # overrides of the REST item body ("ParentList" -> None drops it)
    page_size: int = 3


class Source:
    def __init__(self, item: Item, faults: Faults | None = None) -> None:
        self.item = item
        self.f = faults or Faults()
        self.downloads: dict[str, str] = {}
        self.calls: list[str] = []

    def _fault(self, which: int | str | None, request: httpx.Request) -> httpx.Response | None:
        if which is None:
            return None
        if which == "timeout":
            raise httpx.ReadTimeout("fake timeout", request=request)
        if isinstance(which, int):
            headers = {"Retry-After": "0"} if which == 429 else {}
            return httpx.Response(which, headers=headers, json={"error": {"code": "fault"}})
        return None

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        self.calls.append(f"{request.method} {url.host}{url.path}")
        if url.host == "graph.microsoft.com":
            return self.graph(request)
        if url.host == HOST:
            return self.rest(request)
        return httpx.Response(404)

    # --- Graph
    def graph(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1.0")
        item = self.item
        if path == f"/drives/{DRIVE}":
            if (r := self._fault(self.f.graph_drive, request)) is not None:
                return r
            return httpx.Response(200, json={"id": DRIVE, "sharePointIds": {"siteUrl": SITE, "listId": "list-guid"}})
        if path == f"/sites/{SITE_ID}":
            return httpx.Response(200, json={"id": SITE_ID, "webUrl": SITE})
        if path == f"/drives/{DRIVE}/items/{ITEM}":
            url = f"https://{HOST}/_layouts/15/download.aspx?UniqueId={UID}&tempauth=current"
            self.downloads[url] = item.current.text
            return httpx.Response(200, json={"id": ITEM, "name": "contract.pdf", "@microsoft.graph.downloadUrl": url})
        prefix = f"/drives/{DRIVE}/items/{ITEM}/versions/"
        if path.startswith(prefix) and path.endswith("/content"):
            if (r := self._fault(self.f.graph_content, request)) is not None:
                return r
            label = path[len(prefix):-len("/content")]
            match = [v for v in item.history if v.label == label]
            if not match:
                return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
            if label == item.current.label:
                return httpx.Response(400, json={"error": {"code": "invalidRequest"}})
            url = f"https://{HOST}/_layouts/15/download.aspx?UniqueId={UID}&ver={label}&tempauth=x"
            self.downloads[url] = match[0].text
            if self.f.graph_content == "200":
                return httpx.Response(200, content=match[0].text.encode())
            if self.f.graph_content == "no-location":
                return httpx.Response(302)
            return httpx.Response(302, headers={"Location": url})
        if url_is_download(request):
            return httpx.Response(200, content=b"redirect followed")
        return httpx.Response(404, json={"error": {"code": "itemNotFound"}})

    # --- SharePoint REST
    def rest(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/_layouts/15/download.aspx"):
            # The redirect middleware followed the 302: the bytes of the version itself.
            qs = parse_qs(request.url.query.decode())
            return httpx.Response(200, content=b"followed:" + qs.get("ver", ["?"])[0].encode())
        path = request.url.path
        qs = parse_qs(request.url.query.decode())
        select = {s.strip() for s in ",".join(qs.get("$select", [])).split(",") if s.strip()}
        expand = {s.strip() for s in ",".join(qs.get("$expand", [])).split(",") if s.strip()}
        item = self.item
        if not path.startswith(f"/sites/legal/_api/web/GetFileById('{UID}')/ListItemAllFields"):
            return httpx.Response(404)
        versions = path.endswith("/versions")
        if (r := self._fault(self.f.rest_versions if versions else self.f.rest_item, request)) is not None:
            return r
        if versions:
            results = [
                {"VersionLabel": v.label, "IsCurrentVersion": v is item.current or v is item.live,
                 "CanvasContent1": f"<div><p>{v.text}</p></div>", "Title": "Contract"}
                for v in item.history
            ]
            random.Random(len(results)).shuffle(results)
            skip = int(qs.get("$skiptoken", ["0"])[0])
            d: dict = {"results": [{k: v for k, v in r.items() if k in select} for r in results[skip: skip + self.f.page_size]]}
            if skip + self.f.page_size < len(results):
                d["__next"] = f"https://{HOST}{path}?$select={','.join(sorted(select))}&$skiptoken={skip + self.f.page_size}"
            return httpx.Response(200, json={"d": d})
        full = {
            "OData__UIVersionString": item.current.label,
            "OData__ModerationStatus": item.status if item.lib.approval else APPROVED,
            "CanvasContent1": f"<div><p>{item.current.text}</p></div>",
            "Title": "Contract",
        }
        body = {k: v for k, v in full.items() if k in select}
        if "ParentList" in expand:
            lib = {"EnableMinorVersions": item.lib.minor, "EnableModeration": item.lib.approval,
                   "DraftVersionVisibility": item.lib.visibility}
            chosen = {k: v for k, v in lib.items() if f"ParentList/{k}" in select}
            if chosen:
                body["ParentList"] = {"__metadata": {"type": "SP.List"}, **chosen}
        for k, v in self.f.wire.items():
            if v is _DROP:
                body.pop(k, None)
            elif k.startswith("ParentList/"):
                parent = body.setdefault("ParentList", {})
                name = k.split("/", 1)[1]
                if v is _DROP_FIELD:
                    parent.pop(name, None)
                else:
                    parent[name] = v
            else:
                body[k] = v
        return httpx.Response(200, json={"d": body})


def url_is_download(request: httpx.Request) -> bool:
    return request.url.path.startswith("/_layouts/15/download.aspx")


_DROP = object()
_DROP_FIELD = object()


def _no_health(*_a: object) -> None:
    raise AssertionError("a download wrote the sync's health")


def build_connector(source: Source, monkeypatch: pytest.MonkeyPatch) -> connector_module.SharePointConnector:
    transport = httpx.MockTransport(source.handle)
    graph_http = GraphClientFactory.create_with_default_middleware(client=_REAL_ASYNC_CLIENT(transport=transport))
    gsc = GraphServiceClient(request_adapter=GraphRequestAdapter(AnonymousAuthenticationProvider(), client=graph_http))
    real = _REAL_ASYNC_CLIENT

    def rest_client(*_a: object, **kw: object) -> httpx.AsyncClient:
        return real(transport=transport, timeout=kw.get("timeout"))

    monkeypatch.setattr(connector_module.httpx, "AsyncClient", rest_client)

    async def no_sleep(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(connector_module.asyncio, "sleep", no_sleep)
    c = connector_module.SharePointConnector.__new__(connector_module.SharePointConnector)
    c.logger = logging.getLogger("test.sharepoint.draft_worlds")
    c.rate_limiter = AsyncLimiter(100000, 1)
    c.connector_name = "SharePoint Online"
    c.connector_id = "conn-worlds"
    c.config_service = SimpleNamespace(get_config=AsyncMock(return_value={}))  # "Include unpublished files" was never saved
    c.client = gsc
    c.msgraph_client = MSGraphClient("SharePoint Online", "conn-worlds", gsc, c.logger)
    c.msgraph_client.rate_limiter = AsyncLimiter(100000, 1)
    # A download never writes the sync's health: the test fails on any call.
    c._health = SimpleNamespace(note=_no_health, skipped=_no_health)

    async def reinit() -> None:
        return None

    async def token(*_a: object, **_k: object) -> str:
        return "token"

    c._reinitialize_credential_if_needed = reinit
    c._get_sharepoint_access_token = token

    async def kept_settings(_key: str) -> dict:
        # The last complete sync read the library as it is now.
        lib = source.item.lib
        return {"digest": settings_digest({"EnableMinorVersions": lib.minor, "EnableModeration": lib.approval,
                                           "DraftVersionVisibility": lib.visibility})}

    c.drive_delta_sync_point = SimpleNamespace(read_sync_point=kept_settings)
    return c


def file_record() -> SimpleNamespace:
    return SimpleNamespace(id="rec-worlds", record_type=RecordType.FILE, external_record_group_id=DRIVE,
                           external_record_id=ITEM, external_revision_id=f'"{{{UID.upper()}}},12"',
                           record_name="contract.pdf")


async def served_file(c, source: Source) -> tuple[str, str | None]:
    """('served', text) | ('refused', None)."""
    try:
        url = await c.get_signed_url(file_record())
    except (HTTPException, Exception):
        return "refused", None
    if not url:
        return "refused", None
    return "served", source.downloads.get(url, f"<unknown url {url}>")


async def served_page(c, source: Source) -> tuple[str, str | None]:
    try:
        html = await c._get_page_content(SITE_ID, UID)
    except (HTTPException, Exception):
        return "refused", None
    if not html:
        return "refused", None
    texts = [v.text for v in source.item.history if v.text in html]
    return "served", (texts[0] if texts else "")


def classify(item: Item, outcome: tuple[str, str | None]) -> str:
    kind, text = outcome
    shown = item.shown_text()
    if kind == "refused":
        return "ok" if shown is None else "under"
    if text == shown:
        return "ok"
    if text == "" and shown is None:
        return "ok"
    return "OVER"


def summary(results: list[tuple[Item, str]]) -> dict:
    out: dict = {}
    for _item, verdict in results:
        out[verdict] = out.get(verdict, 0) + 1
    return out


def describe(item: Item) -> str:
    return json.dumps({"lib": item.lib.__dict__, "status": item.status,
                       "history": [(v.label, v is item.live) for v in item.history]})


# ---------------------------------------------------------------- generated worlds
@pytest.mark.timeout(600)
@pytest.mark.parametrize("kind", ["file", "page"])
async def test_generated_worlds_never_serve_a_version_readers_do_not_see(kind, monkeypatch) -> None:
    rng = random.Random(SEED + (0 if kind == "file" else 1))
    _texts.seed(SEED)
    results, over = [], []
    for _ in range(WORLDS):
        item = generate(rng)
        source = Source(item, Faults(page_size=rng.choice([1, 2, 3, 50])))
        c = build_connector(source, monkeypatch)
        outcome = await (served_file(c, source) if kind == "file" else served_page(c, source))
        verdict = classify(item, outcome)
        results.append((item, verdict))
        if verdict == "OVER":
            over.append(describe(item) + f" served={outcome}")
    stats = summary(results)
    print(f"\n{kind} seed={SEED} worlds={WORLDS}: {stats}")
    hidden = [i for i, _ in results if i.lib.visibility != READER and (i.lib.minor or i.lib.approval)
              and not i.current.published]
    print(f"{kind}: worlds whose current version is hidden from readers: {len(hidden)}")
    assert not over, "\n".join(over[:10])


# ---------------------------------------------------------------- named worlds (the brief's list)
def world(lib: Library, ops: str) -> Item:
    item = Item(lib)
    for op in ops.split():
        getattr(item, op)()
    return item


NAMED = {
    # label "3.0" published, then drafts 3.1..3.5 hidden from readers
    "minor-3.5-over-3.0": (Library(True, False, AUTHOR), "save publish save publish save publish " + "save " * 5),
    # 9 majors then 10.0 then a draft 10.1 (10.0 > 9.0 numerically)
    "ten-majors": (Library(True, False, APPROVER), "save publish " * 10 + "save"),
    # several majors: the newest earlier major wins
    "several-majors": (Library(True, False, AUTHOR), "save publish save save publish save publish save save"),
    # pending version in an approval library with minor versions
    "pending-minor-approval": (Library(True, True, APPROVER), "save publish approve save publish"),
    # rejected version
    "rejected": (Library(True, True, AUTHOR), "save publish approve save publish reject"),
    # pending in an approval library without minor versions
    "pending-major-only-approval": (Library(False, True, APPROVER), "save publish approve save"),
    # never published
    "never-published": (Library(True, False, AUTHOR), "save save save"),
    "never-approved": (Library(True, True, APPROVER), "save publish"),
    # taken back: nothing is published, whatever the history holds
    "first-version-taken-back": (Library(True, False, AUTHOR), "save publish unpublish"),
    "taken-back": (Library(True, False, AUTHOR), "save publish save publish unpublish"),
    "taken-back-and-edited": (Library(True, False, AUTHOR), "save publish save publish unpublish save"),
    "taken-back-with-approval": (Library(True, True, APPROVER), "save publish approve save publish approve unpublish"),
    "published-again": (Library(True, False, AUTHOR), "save publish save publish unpublish publish"),
    "published-again-then-edited": (Library(True, False, AUTHOR), "save publish save publish unpublish publish save"),
    # drafts shown to readers: the current draft is correct
    "drafts-shown": (Library(True, True, READER), "save publish approve save"),
    # no drafting at all
    "plain": (Library(False, False, AUTHOR), "save save save"),
}


@pytest.mark.parametrize("name", list(NAMED))
@pytest.mark.parametrize("kind", ["file", "page"])
async def test_named_worlds(name, kind, monkeypatch) -> None:
    lib, ops = NAMED[name]
    item = world(Library(**lib.__dict__), ops)
    source = Source(item)
    c = build_connector(source, monkeypatch)
    outcome = await (served_file(c, source) if kind == "file" else served_page(c, source))
    verdict = classify(item, outcome)
    print(f"\nnamed {name} {kind}: {describe(item)} -> {outcome[0]} {verdict}")
    assert verdict in ("ok", "under"), f"{verdict}: {outcome}"
    assert (outcome[0] == "refused") == (item.shown_text() is None), "what is published is read"


@pytest.mark.parametrize(("label", "expect_refused"), [
    ("3.0.1", True), ("", True), ("v3.1", True), ("3", True), ("3.", True), ("-1.1", True), (None, True),
    ("3.1 ", True), ("03.1", False), ("3.10", False),
])
async def test_malformed_current_labels_read_no_draft(label, expect_refused, monkeypatch) -> None:
    item = world(Library(True, False, AUTHOR), "save publish save publish save")  # 2.0 then draft 2.1
    source = Source(item, Faults(wire={"OData__UIVersionString": label}))
    c = build_connector(source, monkeypatch)
    kind, text = await served_file(c, source)
    assert text != item.current.text, "draft served"
    if expect_refused:
        assert kind == "refused", (kind, text)


@pytest.mark.parametrize("wire", [
    {"ParentList": _DROP},
    {"ParentList/DraftVersionVisibility": _DROP_FIELD},
    {"ParentList/DraftVersionVisibility": "0"},
    {"ParentList/DraftVersionVisibility": None},
    {"ParentList/DraftVersionVisibility": True},
    {"ParentList/DraftVersionVisibility": False},
    {"ParentList/DraftVersionVisibility": 0.0},
    {"ParentList/EnableMinorVersions": "true", "ParentList/EnableModeration": "false"},
    {"ParentList/EnableModeration": _DROP_FIELD},
    {"ParentList/EnableMinorVersions": _DROP_FIELD, "ParentList/EnableModeration": _DROP_FIELD},
    {"OData__ModerationStatus": _DROP},
    {"OData__ModerationStatus": "0"},
    {"OData__ModerationStatus": False},
    {"ParentList": "not-a-dict"},
])
@pytest.mark.parametrize("kind", ["file", "page"])
async def test_unknown_or_odd_settings_never_read_the_draft(wire, kind, monkeypatch) -> None:
    # Approval + minor, drafts hidden; the current version is a pending minor.
    item = world(Library(True, True, APPROVER), "save publish approve save publish")
    source = Source(item, Faults(wire=wire))
    c = build_connector(source, monkeypatch)
    outcome = await (served_file(c, source) if kind == "file" else served_page(c, source))
    assert outcome[1] != item.current.text, f"draft served with {wire}"
    assert classify(item, outcome) in ("ok", "under")


# What a failed read answers: a refusal keeps its kind, a throttle its Retry-After, an outage stays retryable (5xx),
# and nothing is a 422 (which indexing never retries) unless SharePoint said the item cannot be read as asked.
FAULTS = [
    ("rest_item", 403, 403), ("rest_item", 404, 404), ("rest_item", 429, 429), ("rest_item", 500, 502),
    ("rest_item", 502, 502), ("rest_item", 503, 502), ("rest_item", "timeout", 504),
    ("rest_versions", 403, 403), ("rest_versions", 429, 429), ("rest_versions", 500, 502),
    ("rest_versions", 503, 502), ("rest_versions", "timeout", 504),
    ("graph_content", 403, 403), ("graph_content", 404, 404), ("graph_content", 429, 429),
    ("graph_content", 500, 502), ("graph_content", "timeout", 504), ("graph_content", "no-location", 502),
    ("graph_content", "200", 502),
    ("graph_drive", 500, 502), ("graph_drive", 403, 403), ("graph_drive", "timeout", 504),
]


@pytest.mark.parametrize(("where", "fault", "status"), FAULTS)
async def test_every_fault_reads_nothing_and_answers_its_kind(where, fault, status, monkeypatch) -> None:
    item = world(Library(True, False, AUTHOR), "save publish save")  # 1.0 + draft 1.1
    source = Source(item, Faults(**{where: fault}))
    c = build_connector(source, monkeypatch)

    with pytest.raises(HTTPException) as refused:
        await c.get_signed_url(file_record())

    assert refused.value.status_code == status
    if status == 429:
        assert (refused.value.headers or {}).get("Retry-After") == "0"


@pytest.mark.parametrize("where", ["rest_item", "rest_versions"])
async def test_page_rest_faults_read_nothing(where, monkeypatch) -> None:
    for status in (403, 429, 500, 503, "timeout"):
        item = world(Library(True, False, AUTHOR), "save publish save")
        source = Source(item, Faults(**{where: status}))
        c = build_connector(source, monkeypatch)
        kind, text = await served_page(c, source)
        assert text != item.current.text and kind == "refused", (status, kind)


async def test_the_302_is_not_followed_and_its_target_is_the_version(monkeypatch) -> None:
    item = world(Library(True, False, AUTHOR), "save publish save publish save")  # 2.0 + 2.1
    source = Source(item)
    c = build_connector(source, monkeypatch)
    url = await c.get_signed_url(file_record())
    assert url.startswith(f"https://{HOST}/_layouts/15/download.aspx") and "ver=2.0" in url
    assert source.downloads[url] == item.shown_text()
    # Nothing fetched the target itself (the redirect middleware did not follow it).
    assert not any("download.aspx" in call for call in source.calls)


@pytest.mark.parametrize(("ops", "first", "again"), [
    ("save publish", 3, 2),  # the library's ids (once), the item's version, the current download URL
    ("save publish save", 4, 3),  # + the version list (one page) and the earlier version's redirect, - the current URL
    ("save publish " * 30 + "save", 7, 6),  # 31 versions at 10 a page: every page of the list
])
async def test_extra_reads_per_download(ops, first, again, monkeypatch) -> None:
    item = world(Library(True, False, AUTHOR), ops)
    source = Source(item, Faults(page_size=10))
    c = build_connector(source, monkeypatch)
    await c.get_signed_url(file_record())
    assert len(source.calls) == first, source.calls
    source.calls.clear()
    await c.get_signed_url(file_record())  # the library's ids are kept
    assert len(source.calls) == again, source.calls


async def test_settings_change_between_downloads_is_read_each_time(monkeypatch) -> None:
    item = world(Library(True, False, READER), "save publish save")  # 1.0 + draft 1.1, drafts shown
    source = Source(item)
    c = build_connector(source, monkeypatch)
    assert (await served_file(c, source))[1] == item.current.text  # readers see the draft: correct
    item.lib.visibility = AUTHOR  # admin hides drafts; nothing about the file changes
    assert (await served_file(c, source))[1] == item.shown_text() != item.current.text


@pytest.mark.parametrize("kind", ["file", "page"])
async def test_versions_that_do_not_say_which_one_is_published_read_nothing(kind, monkeypatch) -> None:
    item = world(Library(True, False, AUTHOR), "save publish save publish save")  # 1.0, 2.0, draft 2.1
    source = Source(item)
    c = build_connector(source, monkeypatch)
    versions = c._item_versions

    async def without_the_flag(*args: object) -> dict:
        return {label: {k: v for k, v in version.items() if k != "IsCurrentVersion"} for label, version in (await versions(*args)).items()}

    monkeypatch.setattr(c, "_item_versions", without_the_flag)
    assert await (served_file(c, source) if kind == "file" else served_page(c, source)) == ("refused", None)


async def test_a_published_version_deleted_from_the_history_is_not_replaced_by_an_older_one(monkeypatch) -> None:
    item = world(Library(True, False, AUTHOR), "save publish save publish save")  # 1.0, 2.0, 2.1
    item.history, item.live = [v for v in item.history if v.label != "2.0"], None
    source = Source(item)
    assert await served_file(build_connector(source, monkeypatch), source) == ("refused", None)
