"""A fake SharePoint tenant for the folder picker tests: sites and subsites, libraries, folder trees and search.

``Tenant`` answers the Graph routes the picker reads (the root site, the site list, a site read with its libraries
and subsites expanded, subsite and library listings, children listings, item reads and ``search/query``), paged as
Graph pages them, so a test can build hundreds of sites and deep trees without a route per path. It also holds what
the sync would reach (``reachable``), the oracle a full scroll is compared with. Anything else falls through to the
``MicrosoftCloudStub`` routes (sign-in, the connector's init).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, unquote

import httpx
from ms_graph_fakes import GRAPH, MicrosoftCloudStub, graph_error, json_response
from sharepoint_behaviour_fakes import SP_HOST

TENANT_URL = f"https://{SP_HOST}"


def site_id(n: int) -> str:
    return f"{SP_HOST},{n:032x},{n + 7_000_000:032x}"


@dataclass
class Site:
    ident: str
    name: str
    web_url: str
    drives: list[str] = field(default_factory=list)
    subsites: list[str] = field(default_factory=list)
    hidden_drives: list[str] = field(default_factory=list)  # Site Assets and the like: not in /drives


@dataclass
class Drive:
    ident: str
    name: str
    web_url: str
    site: str


@dataclass
class Item:
    ident: str
    name: str
    parent: str  # "root" or a folder id
    drive: str
    folder: bool = True
    package: bool = False
    remote: bool = False
    doc_id: int = 0


class Tenant(MicrosoftCloudStub):
    """The stub, with a tenant behind it. ``fail`` maps a path (or a path regex, as ``re:...``) to an answer that
    replaces the tenant's: an ``httpx.Response``, an exception to raise, or a callable taking the request."""

    def __init__(self) -> None:
        super().__init__()
        self.sites: dict[str, Site] = {}
        self.top: list[str] = []  # the order Graph's site list gives, root excluded
        self.root = ""
        self.drives: dict[str, Drive] = {}
        self.items: dict[tuple[str, str], Item] = {}
        self.sites_page = 3
        self.children_page_cap = 5  # Graph's page size for children, whatever $top asks
        self.fail: dict[str, object] = {}
        self.search_bodies: list[dict[str, Any]] = []
        self._doc = 0
        self._ids = 0

    # -- building --

    def add_site(self, n: int, name: str, *, top: bool = True, parent: str | None = None,
                 web_url: str | None = None) -> Site:
        ident = site_id(n)
        url = web_url or (f"{self.sites[parent].web_url}/{name}" if parent else f"{TENANT_URL}/sites/{name}")
        site = Site(ident, name, url)
        self.sites[ident] = site
        if parent:
            self.sites[parent].subsites.append(ident)
        elif top:
            self.top.append(ident)
        return site

    def add_root(self) -> Site:
        site = self.add_site(1, "root", top=False, web_url=TENANT_URL)
        self.root = site.ident
        return site

    def add_drive(self, site: Site, name: str, *, hidden: bool = False, url_name: str | None = None) -> Drive:
        self._ids += 1
        ident = f"b!drive-{self._ids:04d}"
        drive = Drive(ident, name, f"{site.web_url}/{quote(url_name or name)}", site.ident)
        self.drives[ident] = drive
        (site.hidden_drives if hidden else site.drives).append(ident)
        return drive

    def add_folder(self, drive: Drive, name: str, parent: str = "root", **kind: bool) -> Item:
        self._ids += 1
        self._doc += 1
        item = Item(f"01ITEM{self._ids:06d}", name, parent, drive.ident, doc_id=self._doc, **kind)
        self.items[(drive.ident, item.ident)] = item
        return item

    def add_file(self, drive: Drive, name: str, parent: str = "root") -> Item:
        return self.add_folder(drive, name, parent, folder=False)

    def tree(self, drive: Drive, width: int, depth: int, parent: str = "root", prefix: str = "F") -> None:
        """``width`` folders per level, ``depth`` levels down, each with a file beside it."""
        if depth == 0:
            return
        for i in range(width):
            folder = self.add_folder(drive, f"{prefix}{i}", parent)
            self.add_file(drive, f"{prefix}{i}.txt", parent)
            self.tree(drive, width, depth - 1, folder.ident, f"{prefix}{i}-")

    def remove(self, drive_id: str, item_id: str) -> None:
        for key in [k for k, v in self.items.items() if v.drive == drive_id and v.parent == item_id]:
            self.remove(*key)
        self.items.pop((drive_id, item_id), None)

    # -- the oracle --

    def path(self, item: Item) -> str:
        names = [item.name]
        parent = item.parent
        while parent != "root":
            above = self.items[(item.drive, parent)]
            names.insert(0, above.name)
            parent = above.parent
        return "/".join(names)

    def label(self, item: Item) -> str:
        drive = self.drives[item.drive]
        return f"{self.path(item)} ({drive.name} · {self.sites[drive.site].name})"

    def folders_of(self, drive_id: str) -> list[Item]:
        return [i for i in self.items.values() if i.drive == drive_id and i.folder and not i.remote]

    def reachable(self, *, sites: list[str] | None = None, skip_libraries: set[str] = frozenset()) -> dict[str, str]:
        """Every folder the sync reaches, as value to label: discovered sites (or ``sites``), their listed
        libraries but Site Pages and ``skip_libraries``."""
        found: dict[str, str] = {}
        chosen = sites if sites is not None else self.discovered()
        for ident in chosen:
            if ident not in self.sites:
                continue
            for drive_id in self.sites[ident].drives:
                drive = self.drives[drive_id]
                if drive.web_url.lower().endswith("/sitepages") or drive_id in skip_libraries:
                    continue
                for item in self.folders_of(drive_id):
                    found[f"{drive_id}:{item.ident}"] = self.label(item)
        return found

    def discovered(self) -> list[str]:
        out: list[str] = []
        pending = ([self.root] if self.root else []) + [s for s in self.top if s != self.root]
        while pending:
            ident = pending.pop(0)
            site = self.sites[ident]
            if ident in out or "-my.sharepoint.com" in site.web_url or "/contentstorage/" in site.web_url:
                continue
            out.append(ident)
            pending[:0] = site.subsites
        return out

    # -- answering --

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = self.path_of(request)
        for key, answer in self.fail.items():
            if key == path or (key.startswith("re:") and re.fullmatch(key[3:], path)):
                self.requests.append(request)
                if isinstance(answer, BaseException):
                    raise answer
                if callable(answer):
                    return answer(request)
                return httpx.Response(answer.status_code, headers=answer.headers, content=answer.content)
        answer = self._answer(request, path)
        if answer is None:
            return super().__call__(request)
        self.requests.append(request)
        return answer

    def graph_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == "graph.microsoft.com"]

    def _answer(self, request: httpx.Request, path: str) -> httpx.Response | None:
        query = self.query(request)
        if request.method == "POST" and path == "/v1.0/search/query":
            return self._search(request)
        if request.method != "GET":
            return None
        if path == "/v1.0/sites/root" and self.root:
            return json_response(self._site(self.sites[self.root]))
        if path == "/v1.0/sites":
            return self._sites_page(query)
        match = re.fullmatch(r"/v1\.0/sites/([^/]+)(/sites|/drives)?", path)
        if match:
            ident = unquote(match.group(1))
            site = self.sites.get(ident)
            if site is None:
                return graph_error(404, "itemNotFound")
            if match.group(2) == "/sites":
                return json_response({"value": [self._site(self.sites[s]) for s in site.subsites]})
            if match.group(2) == "/drives":
                return json_response({"value": [self._drive(d) for d in site.drives]})
            body = self._site(site)
            expand = query.get("$expand", "")
            if "drives" in expand:
                body["drives"] = [self._drive(d) for d in site.drives]
            if "sites(" in expand:
                body["sites"] = [self._site(self.sites[s]) for s in site.subsites]
            return json_response(body)
        match = re.fullmatch(r"/v1\.0/drives/([^/]+)/items/([^/]+)/children", path)
        if match:
            return self._children(unquote(match.group(1)), unquote(match.group(2)), query)
        match = re.fullmatch(r"/v1\.0/drives/([^/]+)/items/([^/]+)", path)
        if match:
            item = self.items.get((unquote(match.group(1)), unquote(match.group(2))))
            return json_response(self._item(item)) if item else graph_error(404, "itemNotFound")
        return None

    def _site(self, site: Site) -> dict[str, Any]:
        return {"id": site.ident, "name": site.name, "displayName": site.name, "webUrl": site.web_url,
                "siteCollection": {"dataLocationCode": "NAM", "hostname": SP_HOST}}

    def _drive(self, drive_id: str) -> dict[str, Any]:
        drive = self.drives[drive_id]
        return {"id": drive.ident, "name": drive.name, "webUrl": drive.web_url, "driveType": "documentLibrary"}

    def _sites_page(self, query: dict[str, str]) -> httpx.Response:
        # Graph's site list repeats the root site; the picker must not offer it twice.
        listed = [self.root, *self.top] if self.root else list(self.top)
        start = int(query.get("$skiptoken") or 0)
        end = start + self.sites_page
        body: dict[str, Any] = {"value": [self._site(self.sites[s]) for s in listed[start:end]]}
        if end < len(listed):
            body["@odata.nextLink"] = f"{GRAPH}/sites?$select=id&$skiptoken={end}"
        return json_response(body)

    def _item(self, item: Item) -> dict[str, Any]:
        drive = self.drives[item.drive]
        parent_path = "/" + "/".join(self.path(item).split("/")[:-1]) if "/" in self.path(item) else ""
        body: dict[str, Any] = {
            "id": item.ident, "name": item.name,
            "webUrl": f"{drive.web_url}/{quote(self.path(item))}",
            "parentReference": {"driveId": item.drive, "siteId": drive.site,
                                "id": item.parent if item.parent != "root" else "root-id",
                                "path": f"/drives/{item.drive}/root:{parent_path}"},
        }
        if item.folder:
            body["folder"] = {"childCount": sum(1 for i in self.items.values()
                                                if i.drive == item.drive and i.parent == item.ident)}
        else:
            body["file"] = {"mimeType": "text/plain"}
        if item.package:
            body["package"] = {"type": "oneNote"}
        if item.remote:
            body["remoteItem"] = {"id": "elsewhere"}
        return body

    def _children(self, drive_id: str, folder_id: str, query: dict[str, str]) -> httpx.Response:
        if drive_id not in self.drives:
            return graph_error(404, "itemNotFound")
        if folder_id != "root" and (drive_id, folder_id) not in self.items:
            return graph_error(404, "itemNotFound")
        kids = sorted((i for i in self.items.values() if i.drive == drive_id and i.parent == folder_id),
                      key=lambda i: (not i.folder, i.name.lower()))
        size = min(int(query.get("$top") or 200), self.children_page_cap)
        start = int(query.get("$skiptoken") or 0)
        end = start + size
        body: dict[str, Any] = {"value": [self._item(i) for i in kids[start:end]]}
        if end < len(kids):
            body["@odata.nextLink"] = (f"{GRAPH}/drives/{drive_id}/items/{folder_id}/children"
                                       f"?$select=id&$top={size}&$skiptoken={end}")
        return json_response(body)

    def _search(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)["requests"][0]
        self.search_bodies.append(body)
        words = re.findall(r"filename:(\w+)\*", body["query"]["queryString"])
        hits = []
        for item in sorted(self.items.values(), key=lambda i: i.doc_id):
            names = re.findall(r"\w+", item.name.lower())
            if not item.folder or not all(any(n.startswith(w.lower()) for n in names) for w in words):
                continue
            hits.append(item)
        start, size = body.get("from", 0), body.get("size", 25)
        page = hits[start:start + size]
        answer = {"value": [{"hitsContainers": [{
            "hits": [{"hitId": i.ident, "resource": {"@odata.type": "#microsoft.graph.driveItem",
                                                    **{k: v for k, v in self._item(i).items()
                                                       if k in ("id", "name", "webUrl", "parentReference")}}}
                     for i in page],
            "total": len(hits), "moreResultsAvailable": start + size < len(hits),
        }]}]}
        return json_response(answer)
