"""What the SharePoint sync keeps and indexes over many runs, in generated worlds where libraries keep drafts from
readers.

After every run, each stored record is judged against what SharePoint shows readers at that moment: its content as
indexed, and whether it exists at all.

- one library (several files) and Site Pages (pages), each with its own draft settings;
- each item has a simulated history (save, publish, submit, approve, reject, unpublish, version delete). As in a real
  SharePoint, every action names a file in the change list, an edit alone moves the eTag, and the page listing says
  which version a page has (some worlds leave that out)
  settings changes name nothing;
- Graph delta with real tokens (``t<clock>``) and paging (2 per page, ``@odata.nextLink``);
- SharePoint REST answers item state, versions and library settings from the world;
- the "indexer" fetches content (``get_signed_url`` / ``_get_page_content``) for every new record and every content
  update right after the run, from the world as it is then;
- the oracle (not from ``draft_visibility.py``): readers see the current version when the library shows drafts to
  readers or has no drafting
  otherwise the version that is published now (``IsCurrentVersion`` in the item's history);
  otherwise nothing: an item that was taken back shows none of the major versions left in its history.

Verdicts per item after a clean run: ``ok``; ``OVER`` (a record readers can't see, or indexed text from a version
readers can't see); ``under`` (stale but visible, or refused); ``residual`` (a file's published version was deleted from
its history and nothing named the file, which no sync can notice).

``SHAREPOINT_DRAFT_SEED``, ``SHAREPOINT_DRAFT_WORLDS`` and ``SHAREPOINT_DRAFT_RUNS`` choose the generated worlds.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
from collections import Counter
from dataclasses import dataclass, field
from types import SimpleNamespace
from urllib.parse import unquote

import httpx
import pytest
from fastapi import HTTPException
from ms_graph_fakes import (
    FakeCheckpointStore,
    FakeRecordsDb,
    MicrosoftCloudStub,
    graph_error,
    json_response,
    page,
)
from sharepoint_behaviour_fakes import (
    DRIVE_ID,
    LIBRARY_REST,
    LIST_ID,
    MODULE,
    SITE_ID,
    SITE_PAGES_REST,
    SITE_URL,
    delta_path,
    delta_url,
    drive_payload,
    file_item,
    guid_etag,
    ready_connector,
    rest_body,
    rest_results,
    root_item,
    route_sharepoint_http,
    site_payload,
    site_record_group,
    unique_list_items,
)

SEED = int(os.environ.get("SHAREPOINT_DRAFT_SEED", "92122299"))
WORLDS = int(os.environ.get("SHAREPOINT_DRAFT_WORLDS", "12"))
RUNS = int(os.environ.get("SHAREPOINT_DRAFT_RUNS", "6"))
WEB_REST = "/sites/eng/_api/web"
READER, AUTHOR, APPROVER = 0, 1, 2
APPROVED, REJECTED, PENDING, DRAFT = 0, 1, 2, 3
log = logging.getLogger("test.sharepoint.draft_sync_worlds")


# ---------------------------------------------------------------- the world
@dataclass
class Settings:
    minor: bool
    approval: bool
    visibility: int
    included: bool = False  # the connector's own setting: its admin asked for what is not published, too

    def wire(self) -> dict:
        return {"EnableMinorVersions": self.minor, "EnableModeration": self.approval,
                "DraftVersionVisibility": self.visibility}


@dataclass
class Version:
    label: str
    text: str
    published: bool


@dataclass
class Item:
    key: str
    uid: str
    lib: Settings
    history: list[Version] = field(default_factory=list)
    live: Version | None = None  # the version that is published now
    status: int = APPROVED
    major: int = 0
    minor: int = 0
    etag_n: int = 1
    changed_at: int = 0
    residual: bool = False  # a file's published version deleted, and nothing says so

    @property
    def current(self) -> Version:
        return self.history[-1]

    def _text(self, rng: random.Random, kind: str) -> str:
        return f"T{kind}{self.key}{rng.getrandbits(32):08x}"

    def restart(self) -> None:
        self.history.clear()
        self.live, self.major, self.minor = None, 0, 0

    def save(self, rng: random.Random) -> None:
        """An edit: the one action that moves the eTag."""
        lib = self.lib
        self.etag_n += 1
        if not lib.minor and not lib.approval:
            self.major, self.minor = self.major + 1, 0
            self.live = Version(f"{self.major}.0", self._text(rng, "pub"), True)
            self.history.append(self.live)
            self.status = APPROVED
        elif lib.minor:
            self.minor += 1
            self.history.append(Version(f"{self.major}.{self.minor}", self._text(rng, "draft"), False))
            self.status = DRAFT if lib.approval else APPROVED
        else:  # approval, no minor versions: a save waits for approval under the next whole number
            self.major += 1
            self.history.append(Version(f"{self.major}.0", self._text(rng, "pending"), False))
            self.status = PENDING

    def publish(self) -> bool:
        if not self.history or self.current.published:
            return False
        if self.lib.approval:
            self.status = PENDING
        elif self.lib.minor:
            self._make_major()
        return True

    def approve(self) -> bool:
        if self.lib.approval and self.history and self.status == PENDING:
            self._make_major()
            return True
        return False

    def reject(self) -> bool:
        if self.lib.approval and self.history and self.status == PENDING:
            self.status = REJECTED
            return True
        return False

    def unpublish(self) -> bool:
        """The published version goes back to a minor one (``2.0`` -> ``1.1``): readers see nothing, also not ``1.0``."""
        if not (self.lib.minor and self.history and self.current.published):
            return False
        cur, self.live = self.history.pop(), None
        self.major -= 1
        older = [v for v in self.history if v.label.startswith(f"{self.major}.")]
        self.minor = max((int(v.label.split(".")[1]) for v in older), default=0) + 1
        self.history.append(Version(f"{self.major}.{self.minor}", cur.text, False))
        self.status = DRAFT if self.lib.approval else APPROVED
        return True

    def delete_major(self) -> bool:
        """Delete the newest published version that is not current from the history."""
        majors = [i for i, v in enumerate(self.history[:-1]) if v.published]
        if not majors:
            return False
        if self.history.pop(majors[-1]) is self.live:
            self.live = None
        return True

    def _make_major(self) -> None:
        cur = self.history.pop()
        if not cur.label.endswith(".0"):  # what waited under a whole number keeps it
            self.major += 1
        self.minor = 0
        self.live = Version(f"{self.major}.0", cur.text, True)
        self.history.append(self.live)
        self.status = APPROVED

    # --- oracle
    def drafts_visible(self) -> bool:
        lib = self.lib
        return lib.included or lib.visibility == READER or (not lib.minor and not lib.approval)

    def shown(self) -> Version | None:
        if not self.history:
            return None
        return self.current if self.drafts_visible() else self.live

    def visible_texts(self) -> set[str]:
        if self.drafts_visible():
            return {v.text for v in self.history}
        return {v.text for v in self.history if v.published}


class World(MicrosoftCloudStub):
    """The fake SharePoint: routes by path first, then the stub's own routes (tokens, permissions)."""

    def __init__(self, rng: random.Random, n_files: int = 4, n_pages: int = 2) -> None:
        super().__init__()
        self.rng = rng
        self.clock = 1
        self.lib = Settings(rng.random() < 0.7, rng.random() < 0.35, rng.choice([READER, AUTHOR, APPROVER]))
        self.pages_lib = Settings(rng.random() < 0.7, rng.random() < 0.35, rng.choice([READER, AUTHOR, APPROVER]))
        self.files: dict[str, Item] = {}
        self.pages: dict[str, Item] = {}
        self.n = 0
        for _ in range(n_files):
            self.new_item(self.files, self.lib, "f")
        for _ in range(n_pages):
            self.new_item(self.pages, self.pages_lib, "p")
        # faults (cleared after each run unless sticky)
        self.says_the_version = rng.random() < 0.8  # whether the page listing carries publishingState
        self.changes_link: str | None = None
        self.fail_next_page = False
        self.fail_item_state: set[str] = set()
        self.fail_settings = False
        self.fail_version_fields: set[str] = set()
        self.fail_columns_list = False
        self.flip_mid_run: int | None = None  # after this many item-state reads, change the library's visibility
        self.item_state_reads = 0
        self.stream_fault: tuple[str, object] | None = None

    def new_item(self, into: dict, lib: Settings, prefix: str) -> Item:
        self.n += 1
        key = f"{prefix}{self.n}"
        uid = f"a1b2c3d4-0000-4000-8000-{self.n:012x}"
        item = Item(key, uid, lib, changed_at=self.clock)
        item.save(self.rng)
        into[key] = item
        return item

    def touch(self, item: Item) -> None:
        """The change list names the file. Its eTag moved only if it was edited (``Item.save``)."""
        self.clock += 1
        item.changed_at = self.clock
        item.residual = False

    # --- what happens between runs
    def act(self) -> list[str]:
        rng, done = self.rng, []
        for _ in range(rng.randint(1, 4)):
            op = rng.random()
            pool = self.files if rng.random() < 0.7 or not self.pages else self.pages
            lib = self.lib if pool is self.files else self.pages_lib
            if op < 0.07:
                self.clock += 1  # first: what is made in the moment of the last sync is not in its changes
                self.new_item(pool, lib, "f" if pool is self.files else "p")
                done.append("new")
                continue
            if op < 0.17:
                which = rng.choice(["visibility", "minor", "approval"])
                if which == "visibility":
                    lib.visibility = rng.choice([READER, AUTHOR, APPROVER])
                elif which == "minor" and all(i.current.published for i in pool.values()):
                    lib.minor = not lib.minor
                elif which == "approval":
                    lib.approval = not lib.approval
                    for i in pool.values():
                        if lib.approval and i.current.published:
                            i.status = APPROVED
                self.clock += 1
                done.append(f"settings:{which}")
                continue
            item = rng.choice(list(pool.values()))
            if op < 0.45:
                item.save(rng)
                self.touch(item)
                done.append("save")
            elif op < 0.6:
                if item.publish():
                    self.touch(item)
                    done.append("publish")
            elif op < 0.72:
                if item.approve():
                    self.touch(item)
                    done.append("approve")
            elif op < 0.8:
                if item.reject():
                    self.touch(item)
                    done.append("reject")
            elif op < 0.88:
                if item.unpublish():
                    self.touch(item)
                    done.append("unpublish")
            elif item.delete_major():
                named = rng.random() < 0.5
                if named:
                    self.touch(item)
                else:
                    self.clock += 1
                    item.residual = pool is self.files
                done.append(f"delete-major:{'named' if named else 'not-named'}")
        return done

    # --- wire
    def etag(self, item: Item) -> str:
        return guid_etag(item.uid, item.etag_n)

    def drive_item(self, item: Item) -> dict:
        body = file_item(item.key, f"{item.key}.pdf", etag=self.etag(item), xor=f"x-{item.current.text}")
        body["@microsoft.graph.downloadUrl"] = f"https://download.example/{item.key}/cur/{item.current.label}"
        return body

    def site_page(self, item: Item) -> dict:
        # A major version that waits for approval is listed as published, too: the listing says nothing of its approval.
        state = {"level": "published" if item.current.label.endswith(".0") else "draft", "versionId": item.current.label}
        return {**({"publishingState": state} if self.says_the_version else {}),
                "@odata.type": "#microsoft.graph.sitePage", "id": item.uid, "name": f"{item.key}.aspx",
                "title": item.key, "eTag": f"pe-{item.etag_n}", "webUrl": f"{SITE_URL}/SitePages/{item.key}.aspx",
                "createdDateTime": "2024-02-01T00:00:00Z", "lastModifiedDateTime": "2024-02-01T00:00:00Z"}

    def item_state(self, item: Item, lib: Settings, *, canvas: bool) -> dict:
        body = {"OData__UIVersionString": item.current.label,
                "OData__ModerationStatus": item.status if lib.approval else APPROVED, "ParentList": lib.wire()}
        if canvas:
            body["CanvasContent1"] = f"<div><p>{item.current.text}</p></div>"
            body["Title"] = item.key
        return body

    def by_uid(self, uid: str) -> tuple[Item, Settings, bool] | None:
        for item in self.files.values():
            if item.uid.lower() == uid.lower():
                return item, self.lib, False
        for item in self.pages.values():
            if item.uid.lower() == uid.lower():
                return item, self.pages_lib, True
        return None

    def delta(self, request: httpx.Request) -> httpx.Response:
        token = self.query(request).get("token")
        if token and token.startswith("n"):
            since, offset = (int(x) for x in token[1:].split("_"))
            if self.fail_next_page:
                return graph_error(400, "invalidRequest", "page refused")
        else:
            since = int(token[1:]) if token else -1
            offset = 0
        changed = [i for i in self.files.values() if since < 0 or i.changed_at > since]
        chunk = changed[offset:offset + 2]
        values = [self.drive_item(i) for i in chunk]
        if offset + 2 < len(changed):
            return json_response(page(values, next_link=delta_url(f"n{since}_{offset + 2}")))
        if since >= 0:
            self.changes_link = delta_url(f"t{self.clock}")  # a list of changes was read to its end
        return json_response(page(values, delta_link=delta_url(f"t{self.clock}")))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = unquote(self.path_of(request))
        host = request.url.host
        if self.stream_fault is not None:
            answer = self.injected(path, request)
            if answer is not None:
                self.requests.append(request)
                return answer
        if request.method == "GET" and host == "graph.microsoft.com":
            if path == delta_path():
                self.requests.append(request)
                return self.delta(request)
            if path == f"/v1.0/sites/{SITE_ID}/pages":
                self.requests.append(request)
                return json_response(page([self.site_page(i) for i in self.pages.values()]))
            prefix = f"/v1.0/drives/{DRIVE_ID}/items/"
            if path.startswith(prefix):
                rest = path[len(prefix):].split("/")
                item = self.files.get(rest[0])
                if item is not None:
                    self.requests.append(request)
                    return self.graph_item(item, rest[1:], request)
            if path == f"/v1.0/drives/{DRIVE_ID}/list/columns":
                self.requests.append(request)
                if self.fail_columns_list:
                    return graph_error(503, "serviceNotAvailable")
                return json_response(page([{"name": "Amount", "displayName": "Amount"}]))
        if request.method == "GET" and host == "contoso.sharepoint.com":
            if path == LIBRARY_REST or path == SITE_PAGES_REST:
                self.requests.append(request)
                lib = self.lib if path == LIBRARY_REST else self.pages_lib
                if self.fail_settings and "DraftVersionVisibility" in self.query(request).get("$select", ""):
                    return httpx.Response(403)
                return json_response(rest_body({"Id": LIST_ID, "HasUniqueRoleAssignments": False, **lib.wire()}))
            marker = f"{WEB_REST}/GetFileById('"
            if path.startswith(marker):
                uid, _, tail = path[len(marker):].partition("')")
                found = self.by_uid(uid)
                if found is not None:
                    self.requests.append(request)
                    item, lib, is_page = found
                    if tail == "/ListItemAllFields":
                        self.item_state_reads += 1
                        if self.flip_mid_run is not None and self.item_state_reads == self.flip_mid_run:
                            lib.visibility = READER if lib.visibility != READER else AUTHOR
                            self.clock += 1
                        if item.key in self.fail_item_state:
                            return httpx.Response(403)
                        return json_response(rest_body(self.item_state(item, lib, canvas=is_page)))
                    if tail == "/ListItemAllFields/versions":
                        return json_response(rest_results(*[
                            {"VersionLabel": v.label, "IsCurrentVersion": v is item.current or v is item.live,
                             "Title": item.key, "CanvasContent1": f"<div><p>{v.text}</p></div>"}
                            for v in reversed(item.history)]))
        return super().__call__(request)

    def injected(self, path: str, request: httpx.Request) -> httpx.Response | None:
        target, kind = self.stream_fault
        hit = {
            "rest_item": path.startswith(f"{WEB_REST}/GetFileById(") and path.endswith("/ListItemAllFields"),
            "graph_drive": path == f"/v1.0/drives/{DRIVE_ID}",
            "versions": path.startswith(f"{WEB_REST}/GetFileById(") and path.endswith("/versions"),
            "content": path.endswith("/content") and "/versions/" in path,
        }[target]
        if not hit:
            return None
        if kind == "timeout":
            raise httpx.ReadTimeout("injected timeout", request=request)
        if kind == "200":
            return httpx.Response(200, content=b"bytes")
        if kind == "noloc":
            return httpx.Response(302)
        return httpx.Response(int(kind), headers={"Retry-After": "7"} if kind in (429, 503) else ({"Retry-After": "0"} if kind == 500 else {}),
                              json={"error": {"code": "injected", "message": "injected"}})

    def graph_item(self, item: Item, rest: list[str], request: httpx.Request) -> httpx.Response:
        if not rest:
            return json_response(self.drive_item(item))
        if rest == ["permissions"]:
            return json_response({"value": []})
        if len(rest) == 3 and rest[0] == "versions" and rest[2] == "content":
            if not any(v.label == rest[1] for v in item.history):
                return graph_error(404, "itemNotFound")
            return httpx.Response(302, headers={"Location": f"https://download.example/{item.key}/v/{rest[1]}"})
        if rest == ["listItem"]:
            return json_response({"id": "1", "fields": {"Amount": f"COL-{item.current.text}"}})
        if len(rest) == 4 and rest[:2] == ["listItem", "versions"] and rest[3] == "fields":
            if item.key in self.fail_version_fields:
                return graph_error(503, "serviceNotAvailable")
            version = next((v for v in item.history if v.label == rest[2]), None)
            if version is None:
                return graph_error(404, "itemNotFound")
            return json_response({"Amount": f"COL-{version.text}"})
        return graph_error(404, "itemNotFound")

    def text_of_url(self, item: Item, url: str) -> str | None:
        kind, label = url.rsplit("/", 2)[-2:]
        version = next((v for v in item.history if v.label == label), None)
        return version.text if version else None


# ---------------------------------------------------------------- the harness
# What indexing tries again (``services/messaging/error_classifier.py``): a 429 waits out its Retry-After.
RETRIED = frozenset({408, 409, 429, 500, 502, 503, 504})


class Harness:
    """Runs the sync and plays the indexer. After a run (or, ``eager``, the moment a record event is published, as the
    asynchronous indexer may: before the run keeps a library's digest) it fetches each new or changed record. A fetch
    answered with an error indexing tries again keeps what the record had indexed and is tried again after the run, as
    the waited-out retry would be; any other error leaves the record with nothing indexed. A record indexed at its
    revision is not fetched again, as the indexer skips it (``connector_off_events.revision_indexed``)."""

    def __init__(self, world: World, connector, db: FakeRecordsDb, checkpoints: FakeCheckpointStore) -> None:
        self.world, self.connector, self.db, self.checkpoints = world, connector, db, checkpoints
        self.indexed: dict[str, str | None] = {}
        self.indexed_revision: dict[str, str | None] = {}
        self.retry: set[str] = set()
        self.seen_content = 0
        self.seen_batches = 0
        self.is_eager = False

    def eager(self) -> None:
        db, new_records, content = self.db, self.db.on_new_records, self.db.on_record_content_update

        async def on_new_records(batch, **kw) -> None:
            fresh = [r for r, _ in batch if r.external_record_id not in db.records]
            await new_records(batch, **kw)
            for record in fresh:
                await self.index_one(record.external_record_id)

        async def on_record_content_update(record) -> None:
            await content(record)
            await self.index_one(record.external_record_id)

        db.on_new_records, db.on_record_content_update = on_new_records, on_record_content_update
        self.is_eager = True

    async def run(self) -> None:
        c = self.connector
        c._reset_permission_caches()
        c._metadata_reader().new_sync()
        c._health = type(c._health)()
        before = set(self.db.records)
        await c._sync_site_content(site_record_group(c))
        if self.is_eager:
            self.seen_content, self.seen_batches = len(self.db.content_updates), len(self.db.record_batches)
        else:
            await self.index(before)
        for ext in sorted(self.retry):
            await self.index_one(ext)

    async def index(self, before: set[str]) -> None:
        events = list(self.db.content_updates[self.seen_content:])
        for batch in self.db.record_batches[self.seen_batches:]:
            events += [r for r in batch if r.external_record_id not in before]
        self.seen_content, self.seen_batches = len(self.db.content_updates), len(self.db.record_batches)
        for record in events:
            await self.index_one(record.external_record_id)

    async def index_one(self, ext: str) -> None:
        for gone in set(self.indexed_revision) - set(self.db.records):
            del self.indexed_revision[gone]
        stored = self.db.records.get(ext)
        if stored is None:
            self.retry.discard(ext)
            return
        revision = stored.external_revision_id
        if ext not in self.retry and self.indexed_revision.get(ext) == revision:
            return
        try:
            self.indexed[ext] = await self.fetch(stored)
            self.indexed_revision[ext] = revision
            self.retry.discard(ext)
        except HTTPException as refused:
            self.indexed_revision.pop(ext, None)
            if refused.status_code in RETRIED:
                self.retry.add(ext)
            else:
                self.indexed[ext] = None
                self.retry.discard(ext)

    async def fetch(self, record) -> str | None:
        world = self.world
        if record.record_type == "FILE":
            item = world.files[record.external_record_id]
            url = await self.connector.get_signed_url(record)
            return world.text_of_url(item, url)
        item = next(i for i in world.pages.values() if i.uid == record.external_record_id)
        html = await self.connector._get_page_content(SITE_ID, record.external_record_id, record.external_revision_id)
        return next((v.text for v in item.history if v.text in (html or "")), None)

    def verdicts(self) -> list[tuple[str, str, str]]:
        out = []
        for pool, is_page in ((self.world.files, False), (self.world.pages, True)):
            for item in pool.values():
                ext = item.uid if is_page else item.key
                record = self.db.records.get(ext)
                shown = item.shown()
                if shown is None:
                    out.append((item.key, "ok" if record is None else "residual" if item.residual else "OVER",
                                "listed but never shown"))
                    continue
                if record is None:
                    out.append((item.key, "under", "not listed"))
                    continue
                text = self.indexed.get(ext, "<never indexed>")
                columns = ((getattr(record, "edition_fields", None) or {}).get("columns") or {})
                col = columns.get("Amount")
                if col is not None and col.removeprefix("COL-") not in item.visible_texts():
                    out.append((item.key, "OVER", f"column from a hidden version {col}"))
                    continue
                if text == shown.text:
                    out.append((item.key, "ok", ""))
                elif text in item.visible_texts():
                    out.append((item.key, "residual" if item.residual else "under", "stale visible"))
                elif text is None or text == "<never indexed>":
                    out.append((item.key, "under", "refused / not indexed"))
                else:
                    out.append((item.key, "residual" if item.residual else "OVER", f"indexed hidden text {text}"))
        return out


async def _no_wait(*_: object, **__: object) -> None:
    return None


@pytest.fixture
def make_world(monkeypatch: pytest.MonkeyPatch) -> object:
    async def make(seed: int, *, eager: bool = False, **kw) -> Harness:
        world = World(random.Random(seed), **kw)
        route_sharepoint_http(monkeypatch, world)
        # SharePoint REST retries wait out Retry-After with the connector's own asyncio: here without the wait.
        monkeypatch.setattr(f"{MODULE}.asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": _no_wait}))
        world.on("GET", f"/v1.0/sites/{SITE_ID}/drives", page([drive_payload()]))
        world.on("GET", f"/v1.0/drives/{DRIVE_ID}/root", root_item())
        world.on("GET", "/v1.0/sites", page([]))
        world.on("GET", f"/v1.0/sites/{SITE_ID}", site_payload())
        world.on("GET", f"/v1.0/sites/{SITE_ID}/sites", page([]))
        world.on("GET", f"/v1.0/drives/{DRIVE_ID}", {"id": DRIVE_ID, "sharePointIds": {"listId": LIST_ID, "siteUrl": SITE_URL}})
        world.on("GET", f"{LIBRARY_REST}/items", unique_list_items())
        world.on("GET", f"{LIBRARY_REST}/roleassignments", rest_results())
        world.on("GET", f"{SITE_PAGES_REST}/items", lambda _: json_response(rest_results(*[
            {"Id": n, "UniqueId": i.uid, "HasUniqueRoleAssignments": False, "FileRef": f"/sites/eng/SitePages/{i.key}.aspx"}
            for n, i in enumerate(world.pages.values(), 1)])))
        db, checkpoints = FakeRecordsDb(), FakeCheckpointStore()
        connector = await ready_connector(world, db, checkpoints)
        await connector._get_all_sites()
        harness = Harness(world, connector, db, checkpoints)
        if eager:
            harness.eager()
        return harness

    return make


def digest_key(checkpoints: FakeCheckpointStore, kind: str) -> dict | None:
    # kind "library/" -> this world's one library; "pages/" -> its site's pages
    target = DRIVE_ID if kind == "library/" else SITE_ID
    stored = checkpoints.values_for(f"draft-settings/{kind}{target}")
    return (stored or {}).get("digest")  # a copy of the value: the store updates its dict in place


def token_of(checkpoints: FakeCheckpointStore) -> str | None:
    return (checkpoints.values_for(f"{SITE_ID}/{DRIVE_ID}") or {}).get("deltaLink")


# ---------------------------------------------------------------- generated worlds
def include_unpublished(h: Harness, on: object) -> None:
    """The admin saves the connector's setting; ``None``: it was never saved."""
    h.world.lib.included = h.world.pages_lib.included = on is True
    h.connector.config_service.config["filters"] = {"sync": {"values": {} if on is None else {
        "include_unpublished": {"operator": "is", "type": "boolean", "value": on}}}}


async def _generated_worlds(make_world, *, eager: bool, switched: bool = False) -> tuple[Counter, list]:
    totals: Counter = Counter()
    overs: list = []
    for w in range(WORLDS):
        seed = SEED * 1000 + w
        h = await make_world(seed, eager=eager)
        rng = random.Random(seed ^ 0x5EC92)
        for run in range(RUNS):
            done = h.world.act() if run else []
            if switched and h.world.rng.random() < 0.4:
                include_unpublished(h, not h.world.lib.included)
                done.append(f"included:{h.world.lib.included}")
            fault = rng.random() < 0.3 and run not in (0, RUNS - 1)
            kind = rng.choice(["page", "item", "settings", "flip"]) if fault else None
            digest_before = digest_key(h.checkpoints, "library/")
            token_before = token_of(h.checkpoints)
            if kind == "page":
                h.world.fail_next_page = True
            elif kind == "item" and h.world.files:
                h.world.fail_item_state = {rng.choice(list(h.world.files))}
            elif kind == "settings":
                h.world.fail_settings = True
            elif kind == "flip":
                h.world.flip_mid_run = h.world.item_state_reads + 1
            await h.run()
            h.world.fail_next_page, h.world.fail_item_state, h.world.fail_settings = False, set(), False
            h.world.flip_mid_run = None
            if kind in ("page", "item") and not h.connector._health.complete:
                # An incomplete listing keeps neither a new delta token nor a new digest: it withdraws the one before
                # when it found other settings. The changes, which are read
                # before a library is listed again, keep theirs.
                if token_of(h.checkpoints) not in (token_before, None, h.world.changes_link):
                    overs.append((seed, run, kind, "new delta token after a failed listing", done))
                if digest_key(h.checkpoints, "library/") not in (digest_before, "unsettled") and kind == "page":
                    overs.append((seed, run, kind, "digest kept after a failed page", done))
                totals[f"fault-{kind}-seen"] += 1
            if not fault:
                for key, verdict, why in h.verdicts():
                    totals[verdict] += 1
                    if verdict == "OVER":
                        overs.append((seed, run, key, why, done))
    return totals, overs


@pytest.mark.timeout(900)
async def test_generated_worlds_converge_with_no_over_admit(make_world) -> None:
    """No over-admit with either indexer, and the indexer that fetches while the sync still lists ends no further
    behind than the one that waits for the run: what a fetch could not read yet is read once the settings settle."""
    after, after_overs = await _generated_worlds(make_world, eager=False)
    eager, eager_overs = await _generated_worlds(make_world, eager=True)
    print(f"draft sync worlds seed={SEED} worlds={WORLDS} runs={RUNS}: after-run {dict(after)} eager {dict(eager)}")
    assert not after_overs, after_overs[:10]
    assert not eager_overs, eager_overs[:10]
    assert eager["under"] <= after["under"], (dict(eager), dict(after))


# ---------------------------------------------------------------- named attacks
async def _settle(h: Harness, runs: int = 2) -> None:
    for _ in range(runs):
        await h.run()


def _fix_library(h: Harness, minor: bool, approval: bool, visibility: int, pages: bool = False) -> None:
    lib = h.world.pages_lib if pages else h.world.lib
    lib.minor, lib.approval, lib.visibility = minor, approval, visibility


async def test_partial_listing_failure_keeps_no_digest_and_no_token(make_world) -> None:
    h = await make_world(SEED + 1, n_files=5, n_pages=0)
    _fix_library(h, True, False, READER)
    await _settle(h)
    token = token_of(h.checkpoints)
    digest = digest_key(h.checkpoints, "library/")
    _fix_library(h, True, False, AUTHOR)  # starts hiding drafts: a full listing, 3 pages of 2
    h.world.fail_next_page = True
    await h.run()
    assert not h.connector._health.complete
    assert digest_key(h.checkpoints, "library/") == "unsettled", "neither the new settings are kept nor the ones before"
    assert token_of(h.checkpoints) in (token, None)  # page 1's nextLink may be kept, never a new deltaLink
    h.world.fail_next_page = False
    await h.run()
    assert digest_key(h.checkpoints, "library/") != digest
    assert [v for v in h.verdicts() if v[1] == "OVER"] == []


@pytest.mark.timeout(600)
async def test_a_library_switching_drafts_on_and_off_mid_run(make_world) -> None:
    for seed in range(SEED + 10, SEED + 22):
        h = await make_world(seed, n_files=4, n_pages=2)
        await _settle(h)
        for _ in range(3):
            h.world.act()
            h.world.flip_mid_run = h.world.item_state_reads + 1
            await h.run()
            h.world.flip_mid_run = None
        await _settle(h)
        assert [v for v in h.verdicts() if v[1] == "OVER"] == [], seed


async def test_a_library_that_stops_hiding_drafts_indexes_the_draft_readers_now_see(make_world) -> None:
    """Under-admit probe: hide -> show. Readers now see the current draft; the index should follow."""
    h = await make_world(SEED + 2, n_files=1, n_pages=0)
    _fix_library(h, True, False, AUTHOR)
    item = next(iter(h.world.files.values()))
    item.restart()
    item.save(h.world.rng)            # 0.1
    item.publish()                    # 1.0
    item.save(h.world.rng)            # 1.1 draft
    h.world.touch(item)
    await _settle(h)
    assert h.indexed[item.key] == item.history[0].text  # 1.0
    _fix_library(h, True, False, READER)
    h.world.clock += 1
    await _settle(h)
    assert h.indexed[item.key] == item.current.text, "the draft readers now see is not indexed (stale 1.0)"


async def test_a_published_version_deleted_from_the_history_is_noticed_once_the_file_is_named(make_world) -> None:
    h = await make_world(SEED + 3, n_files=1, n_pages=0)
    _fix_library(h, True, False, AUTHOR)
    item = next(iter(h.world.files.values()))
    item.restart()
    for _ in range(2):
        item.save(h.world.rng)
        item.publish()  # 1.0, then 2.0
    item.save(h.world.rng)                      # 2.1
    h.world.touch(item)
    await _settle(h)
    assert h.indexed[item.key] == item.history[1].text  # 2.0
    item.delete_major()  # 2.0 gone from the history, and no change list says so
    h.world.clock += 1
    await _settle(h)
    assert item.key in h.db.records
    h.world.touch(item)
    await _settle(h)
    assert item.key not in h.db.records, "1.0 is not published again"


@pytest.mark.timeout(600)
async def test_concurrent_runs_on_two_instances_converge(make_world, monkeypatch) -> None:
    for seed in range(SEED + 50, SEED + 58):
        h = await make_world(seed, n_files=5, n_pages=2)
        await _settle(h)
        second = await ready_connector(h.world, h.db, h.checkpoints)
        await second._get_all_sites()
        for _ in range(3):
            h.world.act()
            if h.world.rng.random() < 0.5:
                h.world.lib.visibility = h.world.rng.choice([READER, AUTHOR, APPROVER])
            before = set(h.db.records)
            h.connector._reset_permission_caches()
            second._reset_permission_caches()
            await asyncio.gather(h.connector._sync_site_content(site_record_group(h.connector)),
                                 second._sync_site_content(site_record_group(second)))
            await h.index(before)
        await h.run()
        assert [v for v in h.verdicts() if v[1] == "OVER"] == [], seed


@pytest.mark.timeout(600)
async def test_a_run_with_a_reindex_alongside_converges(make_world) -> None:
    for seed in range(SEED + 70, SEED + 78):
        h = await make_world(seed, n_files=5, n_pages=1)
        await _settle(h)
        trail = []
        for _ in range(3):
            trail.append(h.world.act())
            h.world.lib.visibility = h.world.rng.choice([READER, AUTHOR, APPROVER])
            before = set(h.db.records)
            stored = [r for r in h.db.records.values() if r.record_type == "FILE"]
            h.connector._reset_permission_caches()  # as run_sync does at its start
            await asyncio.gather(h.connector._sync_site_content(site_record_group(h.connector)),
                                 h.connector.reindex_records(stored[:2]))
            await h.index(before)
            await h.index(set())  # reindex writes go through on_new_records
        await _settle(h)
        overs = [v for v in h.verdicts() if v[1] == "OVER"]
        detail = {k: (i.history, i.status, i.lib) for k, i in h.world.files.items() if k in {o[0] for o in overs}}
        assert overs == [], (seed, overs, trail, detail)


async def test_a_failed_item_state_keeps_the_token(make_world) -> None:
    h = await make_world(SEED + 4, n_files=1, n_pages=0)
    item = _two_versions(h)
    await _settle(h)
    token = token_of(h.checkpoints)
    item.save(h.world.rng)
    h.world.touch(item)
    h.world.fail_item_state = {item.key}
    await h.run()
    assert not h.connector._health.complete
    assert token_of(h.checkpoints) == token
    assert item.key in h.db.records and h.indexed[item.key] != item.current.text
    h.world.fail_item_state = set()
    await h.run()
    assert token_of(h.checkpoints) != token


def _only_item(h: Harness, kind: str, *, approval: bool = False) -> Item:
    """The world's one file or page, a first draft (0.1) in a library that keeps drafts from readers."""
    pages = kind == "page"
    _fix_library(h, True, approval, AUTHOR, pages=pages)
    item = next(iter((h.world.pages if pages else h.world.files).values()))
    item.restart()
    item.save(h.world.rng)
    h.world.touch(item)
    return item


async def _world_of_one(make_world, kind: str, seed: int, **more: bool) -> tuple[Harness, Item, str]:
    h = await make_world(SEED + seed, n_files=int(kind == "file"), n_pages=int(kind == "page"))
    item = _only_item(h, kind, **more)
    return h, item, item.uid if kind == "page" else item.key


def _readers_have(h: Harness, ext: str) -> str | None:
    """The text people who may only read find; None when the item is not there."""
    return h.indexed[ext] if ext in h.db.records else None


@pytest.mark.parametrize("says_the_version", [True, False], ids=["the listing says the version", "it does not"])
@pytest.mark.parametrize("kind", ["file", "page"])
async def test_every_step_of_an_item_reaches_the_index_in_the_next_run(make_world, kind, says_the_version) -> None:
    """Of these steps an edit alone moves the eTag."""
    h, item, ext = await _world_of_one(make_world, kind, 5)
    h.world.says_the_version = says_the_version
    first = item.current.text
    await _settle(h)
    assert _readers_have(h, ext) is None, "never published"

    async def after(step: str) -> str | None:
        item.save(h.world.rng) if step == "edit" else getattr(item, step)()
        h.world.touch(item)
        await h.run()
        indexed = len(h.db.content_updates)
        await h.run()
        assert len(h.db.content_updates) == indexed, "a run that finds nothing new indexes nothing again"
        return _readers_have(h, ext)

    assert await after("publish") == first, "published for the first time"
    assert await after("edit") == first, "a newer draft on top"
    second = item.current.text
    assert await after("publish") == second, "the draft is published"
    assert await after("unpublish") is None, "taken back: the first version, still in its history, is not published"
    assert await after("edit") is None
    third = item.current.text
    assert await after("publish") == third, "published again"


@pytest.mark.parametrize("kind", ["file", "page"])
async def test_an_item_published_and_taken_back_between_two_runs_leaves(make_world, kind) -> None:
    """Before and after it is a draft 1.1 over a version 1.0, with one eTag."""
    h, item, ext = await _world_of_one(make_world, kind, 6)
    item.publish()
    item.save(h.world.rng)
    h.world.touch(item)
    await _settle(h)
    assert _readers_have(h, ext) == item.live.text

    item.publish()
    item.unpublish()
    assert item.current.label == "1.1"
    h.world.touch(item)
    await _settle(h)
    assert _readers_have(h, ext) is None


@pytest.mark.parametrize("kind", ["file", "page"])
async def test_an_item_follows_approval_and_rejection(make_world, kind) -> None:
    h, item, ext = await _world_of_one(make_world, kind, 5, approval=True)
    for step, readers_have in (("publish", None), ("approve", "first"), ("save", "first"), ("publish", "first"), ("reject", "first"),
                               ("save", "first"), ("publish", "first"), ("approve", "last")):
        item.save(h.world.rng) if step == "save" else getattr(item, step)()
        h.world.touch(item)
        await _settle(h)
        first = next((v.text for v in item.history if v.label == "1.0"), None)
        assert _readers_have(h, ext) == {None: None, "first": first, "last": item.current.text}[readers_have], step


async def test_a_quiet_run_asks_for_the_version_of_a_page_with_a_draft_only(make_world) -> None:
    h = await make_world(SEED + 9, n_files=0, n_pages=3)
    h.world.says_the_version = True
    _fix_library(h, True, False, AUTHOR, pages=True)
    never, published, edited = h.world.pages.values()
    for item in (never, published, edited):
        item.restart()
        item.save(h.world.rng)
        if item is not never:
            item.publish()
    edited.save(h.world.rng)
    await _settle(h)

    h.world.requests.clear()
    await h.run()

    asked = [unquote(h.world.path_of(r)) for r in h.world.requests if "GetFileById" in unquote(h.world.path_of(r))]
    page = f"{WEB_REST}/GetFileById('{edited.uid}')/ListItemAllFields"
    assert asked == [page, f"{page}/versions"]


# ---------------------------------------------------------------- reindex paths
def _two_versions(h: Harness, *, pages: bool = False) -> Item:
    """A file (or page) with 1.0 published and 1.1 a draft, in a library that hides drafts from readers."""
    _fix_library(h, True, False, AUTHOR, pages=pages)
    item = next(iter((h.world.pages if pages else h.world.files).values()))
    item.restart()
    item.save(h.world.rng)
    item.publish()  # 1.0
    item.save(h.world.rng)                   # 1.1 draft
    h.world.touch(item)
    return item


async def test_a_page_reindexed_before_the_sync_still_leaves_when_readers_see_none(make_world) -> None:
    """R1 through the reindex path: a page's only major deleted and a new draft saved; a reindex runs first."""
    h = await make_world(SEED + 7, n_files=0, n_pages=1)
    page_item = _two_versions(h, pages=True)
    await _settle(h)
    assert page_item.uid in h.db.records
    page_item.save(h.world.rng)               # 1.2 draft
    page_item.delete_major()                  # 1.0 gone: readers see nothing
    h.world.touch(page_item)
    await h.connector.reindex_records([h.db.records[page_item.uid]])
    await _settle(h)
    assert page_item.uid not in h.db.records, "a page no reader sees stays listed after a reindex"


async def test_a_file_reindexed_before_the_sync_still_leaves_when_readers_see_none(make_world) -> None:
    h = await make_world(SEED + 8, n_files=1, n_pages=0)
    item = _two_versions(h)
    await _settle(h)
    item.save(h.world.rng)
    item.delete_major()
    h.world.touch(item)
    await h.connector.reindex_records([h.db.records[item.key]])
    await _settle(h)
    assert item.key not in h.db.records


# ---------------------------------------------------------------- Lows 3-5: every fault at download time has its kind
FAULTS = [("rest_item", k) for k in (403, 404, 429, 500, 503, "timeout")] + \
         [("graph_drive", k) for k in (403, 429, 500, 503, "timeout")] + \
         [("versions", k) for k in (403, 429, 500, "timeout")] + \
         [("content", k) for k in (403, 404, 429, 500, "200", "noloc")]
EXPECTED = {403: 403, 404: 404, 429: 429, 500: 502, 503: 502, "timeout": 504, "200": 502, "noloc": 502}


@pytest.mark.parametrize(("target", "kind"), FAULTS, ids=[f"{t}-{k}" for t, k in FAULTS])
async def test_every_download_fault_reads_nothing_and_answers_its_kind(make_world, target, kind) -> None:
    h = await make_world(SEED + 9, n_files=1, n_pages=0)
    item = _two_versions(h)
    await _settle(h)
    record = h.db.records[item.key]
    fresh = await ready_connector(h.world, h.db, h.checkpoints)  # no drive ids cached yet
    health_before = repr(vars(fresh._health))
    h.world.stream_fault = (target, kind)
    try:
        url = await fresh.get_signed_url(record)
    except HTTPException as e:
        status, retry_after = e.status_code, (e.headers or {}).get("Retry-After")
    else:
        status, retry_after = 200, None
        assert url is None or item.current.label not in url, f"served the draft: {url}"
    finally:
        h.world.stream_fault = None
    assert status == EXPECTED[kind], (target, kind, status)
    if kind == 429:
        assert retry_after == "7"
    assert repr(vars(fresh._health)) == health_before, "a download wrote sync health"


async def test_drafts_shown_and_hidden_again_within_one_run_window(make_world) -> None:
    """The run reads the library's settings once (hiding drafts, digest unchanged). While it runs, the admin shows
    drafts, and an edited file is evaluated against the live settings; then drafts are hidden again before the next
    run, which sees the same digest and an unchanged eTag. The draft must never stay indexed."""
    h = await make_world(SEED + 11, n_files=1, n_pages=0)
    item = _two_versions(h)            # 1.0 published, 1.1 draft, drafts hidden
    await _settle(h)
    assert h.indexed[item.key] == item.history[0].text
    item.save(h.world.rng)             # 1.2 draft, new eTag
    h.world.touch(item)
    h.world.flip_mid_run = h.world.item_state_reads + 1   # shows drafts at the item's state read
    await h.run()
    h.world.flip_mid_run = None
    # The run read the library hiding drafts, so the fetch right after it counts the drafts shown since as hidden.
    assert h.world.lib.visibility == READER and h.indexed[item.key] == item.history[0].text
    h.world.lib.visibility = AUTHOR    # hidden again before the next run, no eTag moves
    h.world.clock += 1
    await _settle(h)
    assert h.indexed[item.key] == item.history[0].text, "the draft stays indexed after drafts are hidden again"


# ---------------------------------------------------------------- the indexer fetching while the sync still lists
async def test_drafts_shown_again_reach_the_index_with_an_eager_indexer(make_world) -> None:
    """The run re-indexes every file of a library that shows drafts again, but keeps its digest only at the end of the
    listing: a fetch before then waits, and is tried again once the settings are kept."""
    h = await make_world(SEED + 12, n_files=1, n_pages=0, eager=True)
    item = _two_versions(h)            # drafts hidden: readers see 1.0
    await _settle(h)
    assert h.indexed[item.key] == item.history[0].text
    h.world.lib.visibility = READER    # drafts shown again: readers see 1.1
    h.world.clock += 1
    await h.run()
    assert h.indexed[item.key] == item.current.text, "the draft readers now see never reaches the index"


@pytest.mark.parametrize("eager", [False, True], ids=["indexer-after-the-run", "eager-indexer"])
async def test_drafts_shown_in_a_window_and_kept_shown_converge(make_world, eager: bool) -> None:
    h = await make_world(SEED + 13, n_files=1, n_pages=0, eager=eager)
    item = _two_versions(h)
    await _settle(h)
    item.save(h.world.rng)
    h.world.touch(item)
    h.world.flip_mid_run = h.world.item_state_reads + 1
    await h.run()
    h.world.flip_mid_run = None
    assert h.indexed[item.key] != item.current.text  # no sync has read drafts shown yet
    await _settle(h)
    assert h.indexed[item.key] == item.current.text, "stays behind while readers see the draft"


async def test_a_page_shown_again_reaches_the_index_with_an_eager_indexer(make_world) -> None:
    h = await make_world(SEED + 14, n_files=0, n_pages=1, eager=True)
    page_item = _two_versions(h, pages=True)
    await _settle(h)
    assert h.indexed[page_item.uid] == page_item.history[0].text
    h.world.pages_lib.visibility = READER
    h.world.clock += 1
    await h.run()
    assert h.indexed[page_item.uid] == page_item.current.text, "the page readers now see never reaches the index"


async def test_approval_only_pending_keeps_the_last_approved(make_world) -> None:
    """Approval on, minor versions off, an edit waits: readers see the last approved N.0."""
    h = await make_world(SEED + 15, n_files=1, n_pages=0)
    _fix_library(h, False, True, AUTHOR)
    item = next(iter(h.world.files.values()))
    item.restart()
    item.save(h.world.rng)
    item.publish()
    item.approve()                     # 1.0 approved
    item.save(h.world.rng)             # 1.1 pending
    h.world.touch(item)
    await _settle(h)
    assert item.key in h.db.records and h.indexed[item.key] == item.history[0].text


async def test_a_failed_settings_reread_at_the_end_reads_the_library_again(make_world, monkeypatch) -> None:
    """Pin: when the end-of-listing settings read fails, the next run reads every file again (nothing changed)."""
    h = await make_world(SEED + 16, n_files=4, n_pages=0)
    _fix_library(h, True, False, AUTHOR)
    for item in h.world.files.values():  # each with a published 1.0 and a draft 1.1, whatever the seed made
        item.restart()
        item.save(h.world.rng)
        item.publish()
        item.save(h.world.rng)
        h.world.touch(item)
    await _settle(h)
    before = len(h.db.content_updates)
    reads = {"n": 0}
    answer = World.__call__

    def flaky(world: World, request: httpx.Request) -> httpx.Response:
        if request.url.host == "contoso.sharepoint.com" and "DraftVersionVisibility" in world.query(request).get("$select", ""):
            reads["n"] += 1
            if reads["n"] == 2:  # the run-start read passes, the end-of-listing read fails
                return httpx.Response(403)
        return answer(world, request)

    with monkeypatch.context() as patched:
        patched.setattr(World, "__call__", flaky)
        await h.run()
    await h.run()
    assert len(h.db.content_updates) - before == 4
