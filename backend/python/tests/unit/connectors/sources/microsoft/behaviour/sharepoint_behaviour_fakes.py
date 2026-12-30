"""Extra fakes for the SharePoint Online behaviour tests.

Besides the Graph SDK, the connector calls SharePoint's own REST API with a
bare ``httpx.AsyncClient`` (site groups, unique permissions) and
``aiohttp.ClientSession`` (site permissions), and builds a fresh ``ClientSecretCredential`` from
``azure.identity.aio`` for every SharePoint token. All of those are pointed at
the same ``MicrosoftCloudStub``; the connector module sees a copy of ``httpx``
and ``aiohttp`` whose client classes use it, so nothing else is affected.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Optional

import aiohttp
import httpx
from ms_graph_fakes import (
    GRAPH,
    TENANT,
    FakeCheckpointStore,
    FakeConfigService,
    FakeRecordsDb,
    MicrosoftCloudStub,
    RecordingNotifications,
    json_response,
    route_microsoft_http,
)

from app.connectors.sources.microsoft.sharepoint_online.connector import (
    SharePointConnector,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    import pytest

    from app.models.entities import RecordGroup

MODULE = "app.connectors.sources.microsoft.sharepoint_online.connector"
CONNECTOR_ID = "sharepoint-1"
SP_HOST = "contoso.sharepoint.com"
SITE_URL = f"https://{SP_HOST}/sites/eng"
SITE_ID = f"{SP_HOST},{'1' * 32},{'2' * 32}"
DRIVE_ID = "b!drive-1"
ROOT_ITEM_ID = "root-item"
CREATED = "2024-01-01T00:00:00Z"
MODIFIED = "2024-05-01T10:00:00Z"


class _AiohttpResponse:
    def __init__(self, answer: httpx.Response) -> None:
        self._answer = answer
        self.status = answer.status_code

    async def __aenter__(self) -> "_AiohttpResponse":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def json(self, **_: object) -> object:
        return json.loads(self._answer.content or b"null")

    async def text(self) -> str:
        return self._answer.text


class _AiohttpSession:
    def __init__(self, stub: MicrosoftCloudStub) -> None:
        self._stub = stub

    async def __aenter__(self) -> "_AiohttpSession":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    def get(self, url: str, headers: Optional[dict[str, str]] = None, **_: object) -> _AiohttpResponse:
        return _AiohttpResponse(self._stub(httpx.Request("GET", url, headers=headers or {})))


def route_sharepoint_http(monkeypatch: pytest.MonkeyPatch, stub: MicrosoftCloudStub) -> None:
    route_microsoft_http(monkeypatch, stub, MODULE, "azure.identity.aio")
    real_async_client = httpx.AsyncClient

    def _async_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(stub)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(f"{MODULE}.httpx", SimpleNamespace(**{**vars(httpx), "AsyncClient": _async_client}))
    # The SharePoint REST clients are built by the read-only guard: its last hop is the stub, the guard stays in front.
    monkeypatch.setattr(
        "app.sources.client.http.read_only.httpx",
        SimpleNamespace(**{**vars(httpx), "AsyncHTTPTransport": lambda *_a, **_k: httpx.MockTransport(stub)}),
    )
    # The connector no longer imports aiohttp; kept for a module that still does.
    monkeypatch.setattr(
        f"{MODULE}.aiohttp", SimpleNamespace(**{**vars(aiohttp), "ClientSession": lambda *a, **k: _AiohttpSession(stub)}),
        raising=False,
    )


def site_payload(site_id: str = SITE_ID, web_url: str = SITE_URL, name: str = "eng") -> dict[str, Any]:
    return {
        "id": site_id, "name": name, "displayName": name.title(), "webUrl": web_url,
        "createdDateTime": CREATED, "lastModifiedDateTime": MODIFIED,
        "siteCollection": {"dataLocationCode": "NAM", "hostname": SP_HOST},
    }


def sharepoint_config() -> dict[str, Any]:
    return {"auth": {"tenantId": TENANT, "clientId": "client-1", "clientSecret": "secret-1", "sharepointDomain": f"https://{SP_HOST}"}}


async def ready_connector(
    stub: MicrosoftCloudStub, db: FakeRecordsDb, checkpoints: FakeCheckpointStore
) -> SharePointConnector:
    stub.on("GET", "/v1.0/sites/root", site_payload())
    db.edge_store = checkpoints
    connector = SharePointConnector(
        logging.getLogger("test.sharepoint"), db, checkpoints,
        FakeConfigService(CONNECTOR_ID, sharepoint_config()), CONNECTOR_ID, "team", "creator-1",
    )
    connector._notification_service = RecordingNotifications()
    connector._notification_cache = {}  # the class-wide repeat filter would carry over between tests
    assert await connector.init() is True
    return connector


@contextlib.contextmanager
def left_out(connector: SharePointConnector, *parts: str) -> Iterator[None]:
    """The run in this block comes to its end without something it could not read, and says so: the platform records it as
    partial. ``parts``: patterns its summary has to show."""
    yield
    coverage = connector.full_sync_coverage()
    assert (coverage.complete, coverage.read_failed) == (True, True)
    told = "; ".join(connector._health.problems)
    assert all(re.search(part, told) for part in parts), told


def drive_path(site_id: str = SITE_ID) -> str:
    return f"/v1.0/sites/{site_id}/drives"


def delta_path(drive_id: str = DRIVE_ID, site_id: str = SITE_ID) -> str:
    return f"/v1.0/sites/{site_id}/drives/{drive_id}/root/delta"


def delta_url(token: str, drive_id: str = DRIVE_ID) -> str:
    return f"{GRAPH}/sites/{SITE_ID}/drives/{drive_id}/root/delta?token={token}"


def drive_payload(drive_id: str = DRIVE_ID, name: str = "Documents") -> dict[str, Any]:
    return {"id": drive_id, "name": name, "driveType": "documentLibrary", "webUrl": f"{SITE_URL}/{name}",
            "createdDateTime": CREATED, "lastModifiedDateTime": MODIFIED}


def root_item() -> dict[str, Any]:
    return {"id": ROOT_ITEM_ID, "name": "root", "root": {}, "folder": {"childCount": 1},
            "eTag": "root-etag", "createdDateTime": CREATED, "lastModifiedDateTime": MODIFIED,
            "parentReference": {"driveId": DRIVE_ID}}


def file_item(item_id: str, name: str, *, etag: str = "e1", xor: str = "h1",
              parent_id: str = ROOT_ITEM_ID, path: str = "/drive/root:",
              list_item_unique_id: str | None = None) -> dict[str, Any]:
    item = {
        "id": item_id, "name": name, "eTag": etag, "cTag": f"c-{etag}", "size": 42,
        "webUrl": f"{SITE_URL}/Documents/{name}",
        "createdDateTime": CREATED, "lastModifiedDateTime": MODIFIED,
        "file": {"mimeType": "application/pdf", "hashes": {"quickXorHash": xor}},
        "parentReference": {"driveId": DRIVE_ID, "id": parent_id, "path": path},
    }
    if list_item_unique_id:
        item["sharepointIds"] = {"listItemUniqueId": list_item_unique_id}
    return item


def deleted_item(item_id: str) -> dict[str, Any]:
    return {"id": item_id, "deleted": {"state": "deleted"}, "file": {}, "parentReference": {"driveId": DRIVE_ID}}


def user_grant(user_id: str, email: str, role: str = "read") -> dict[str, Any]:
    return {"id": f"p-{user_id}", "roles": [role], "grantedToV2": {"user": {"id": user_id, "displayName": email, "email": email}}}


def group_grant(group_id: str, role: str = "read") -> dict[str, Any]:
    return {"id": f"p-{group_id}", "roles": [role], "grantedToV2": {"group": {"id": group_id, "displayName": group_id}}}


def link_grant(scope: str, link_type: str = "view") -> dict[str, Any]:
    return {"id": f"p-link-{scope}", "roles": ["read"], "link": {"scope": scope, "type": link_type}}


def site_group_grant(group_id: str, name: str, role: str = "read") -> dict[str, Any]:
    """A SharePoint site group as Graph lists it on a drive item: ``grantedToV2.siteGroup``."""
    return {"id": f"p-sg-{group_id}", "roles": [role],
            "grantedToV2": {"siteGroup": {"id": group_id, "displayName": name, "loginName": name}}}


def m365_grant(group_id: str, name: str, role: str = "read", *, owners_claim: bool | None = None) -> dict[str, Any]:
    """An M365 group grant; ``owners_claim`` adds the SharePoint claim Graph sends alongside (``_o`` for owners)."""
    granted: dict[str, Any] = {"group": {"id": group_id, "displayName": name}}
    if owners_claim is not None:
        suffix = "_o" if owners_claim else ""
        granted["siteUser"] = {"id": "9", "displayName": name,
                               "loginName": f"c:0o.c|federateddirectoryclaimprovider|{group_id}{suffix}"}
    return {"id": f"p-m365-{group_id}", "roles": [role], "grantedToV2": granted}


def guid_etag(unique_id: str, version: int = 1) -> str:
    """A drive item eTag, which carries the list item's UniqueId: ``"{GUID},n"``."""
    return f'"{{{unique_id.upper()}}},{version}"'


LIST_ID = "bae38f78-8067-48b8-814b-9dc0e7b47dca"
WEB_REST = "/sites/eng/_api/web"
LIBRARY_REST = f"{WEB_REST}/lists(guid'{LIST_ID}')"
SITE_PAGES_REST = f"{WEB_REST}/GetList('/sites/eng/SitePages')"

# A list with neither minor versions nor approval: every reader sees the current version of what is in it.
NO_DRAFTS = {"EnableMinorVersions": False, "EnableModeration": False, "DraftVersionVisibility": 0}

# SharePoint's own permission levels: RoleTypeKind and BasePermissions.Low, whose lowest bit is View Items.
PERMISSION_LEVELS = {
    "Limited Access": (1, 134287360), "Read": (2, 138612833), "Contribute": (3, 1011028719),
    "Design": (4, 1012866047), "Full Control": (5, 4294967295), "Edit": (6, 1011030767),
}


def rest_body(payload: dict[str, Any]) -> dict[str, Any]:
    return {"d": payload}


def rest_results(*entries: dict[str, Any], next_url: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"results": list(entries)}
    if next_url:
        body["__next"] = next_url
    return {"d": body}


def permission_level(name: str, kind: int | None = None, low: int | None = None) -> dict[str, Any]:
    """A role definition as SharePoint REST sends it (64-bit numbers as text); ``kind`` and ``low`` for a level that
    is not one of its English ones."""
    own_kind, own_low = PERMISSION_LEVELS.get(name, (kind, low))
    return {"Name": name, "RoleTypeKind": own_kind,
            "BasePermissions": {"__metadata": {"type": "SP.BasePermissions"}, "High": "48", "Low": str(own_low)}}


def role_assignment(member: dict[str, Any], *levels: str | dict[str, Any]) -> dict[str, Any]:
    bindings = [permission_level(level) if isinstance(level, str) else level for level in levels]
    return {"Member": member, "RoleDefinitionBindings": {"results": bindings}}


def sp_group(group_id: int, title: str) -> dict[str, Any]:
    return {"PrincipalType": 8, "Id": group_id, "Title": title, "LoginName": title}


def sp_user(user_id: int, email: str) -> dict[str, Any]:
    return {"PrincipalType": 1, "Id": user_id, "Title": email, "Email": email,
            "LoginName": f"i:0#.f|membership|{email}"}


def unique_list_items(*items: tuple[int, str]) -> dict[str, Any]:
    return rest_results(*[{"Id": item_id, "UniqueId": unique_id, "HasUniqueRoleAssignments": True}
                          for item_id, unique_id in items])


def serve_library_permissions(
    stub: MicrosoftCloudStub, *, unique: bool = False, unique_items: tuple[tuple[int, str], ...] = (),
    role_assignments: tuple[dict[str, Any], ...] = (), drive_id: str = DRIVE_ID, other_items: tuple[tuple[int, str], ...] = (),
) -> None:
    """The drive's SharePoint ids on Graph, and its list on SharePoint REST. ``other_items`` take their folder's access."""
    stub.on("GET", f"/v1.0/drives/{drive_id}",
            {"id": drive_id, "sharePointIds": {"listId": LIST_ID, "siteUrl": SITE_URL}})
    stub.on("GET", LIBRARY_REST, rest_body({"Id": LIST_ID, "HasUniqueRoleAssignments": unique, **NO_DRAFTS}))
    others = [{"Id": item_id, "UniqueId": unique_id, "HasUniqueRoleAssignments": False} for item_id, unique_id in other_items]
    stub.on("GET", f"{LIBRARY_REST}/items", rest_results(*unique_list_items(*unique_items)["d"]["results"], *others))
    stub.on("GET", f"{LIBRARY_REST}/roleassignments", rest_results(*role_assignments))


def serve_site_pages_permissions(
    stub: MicrosoftCloudStub, unique_items: tuple[tuple[int, str], ...] = (),
    role_assignments_by_item: dict[int, tuple[dict[str, Any], ...]] | None = None,
) -> None:
    """A Site Pages library that follows its site, with every page the site shows; these do not follow it."""
    pages = [page_library_item(item_id, unique_id, f"{unique_id}.aspx", unique=True) for item_id, unique_id in unique_items]
    serve_page_library(stub, *pages, grants=role_assignments_by_item, all_pages=True)


def page_library_item(item_id: int, unique_id: str, place: str, *, unique: bool = False) -> dict[str, Any]:
    """A page or folder of the Site Pages library, ``place`` below it."""
    return {"Id": item_id, "UniqueId": unique_id, "HasUniqueRoleAssignments": unique, "FileRef": f"/sites/eng/SitePages/{place}"}


def serve_page_library(
    stub: MicrosoftCloudStub, *items: dict[str, Any], unique: bool = False,
    grants: dict[int | None, tuple[dict[str, Any], ...]] | None = None, all_pages: bool = False,
) -> None:
    """The Site Pages library with what is in it, and with ``all_pages`` what else the site shows. ``grants``: role assignments by
    item Id, the library's under None."""
    def listed(request: httpx.Request) -> httpx.Response:
        asked, named = stub.query(request)["$select"].split(","), {item["UniqueId"].lower() for item in items}
        shown = [p["id"] for p in stub.shown(f"/v1.0/sites/{SITE_ID}/pages").get("value", [])] if all_pages else []
        others = [page_library_item(100 + n, page_id, f"{page_id}.aspx") for n, page_id in enumerate(shown) if page_id.lower() not in named]
        return json_response(rest_results(*({field: item[field] for field in asked} for item in (*items, *others))))

    stub.on("GET", SITE_PAGES_REST, rest_body({"HasUniqueRoleAssignments": unique, **NO_DRAFTS}))
    stub.on("GET", f"{SITE_PAGES_REST}/items", listed)
    for item_id, assignments in (grants or {}).items():
        holder = SITE_PAGES_REST if item_id is None else f"{SITE_PAGES_REST}/items({item_id})"
        stub.on("GET", f"{holder}/roleassignments", rest_results(*assignments))


def serve_item(stub: MicrosoftCloudStub, item_id: str, permissions: object, drive_id: str = DRIVE_ID) -> None:
    stub.on("GET", f"/v1.0/drives/{drive_id}/items/{item_id}",
            {"id": item_id, "@microsoft.graph.downloadUrl": f"https://download.example/{item_id}"})
    stub.on("GET", f"/v1.0/drives/{drive_id}/items/{item_id}/permissions",
            permissions if not isinstance(permissions, list) else {"value": permissions})


def site_record_group(connector: SharePointConnector) -> RecordGroup:
    from app.models.entities import RecordGroup, RecordGroupType

    return RecordGroup(
        id="site-group-1", name="Eng", external_group_id=SITE_ID, connector_name=connector.connector_name,
        connector_id=CONNECTOR_ID, group_type=RecordGroupType.SHAREPOINT_SITE, web_url=SITE_URL,
    )
