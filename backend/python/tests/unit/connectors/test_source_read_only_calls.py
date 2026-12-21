"""Box and SharePoint sync and permission-sync code calls only read operations of the source.

An install may give these connectors read-only access, and the source's activity log must show no create, change,
move or delete. So every call these files make to the Box data source or the Graph client wrapper must be a named
read below, every Box read must reach a read of the Box SDK, and no file may send an HTTP write (post, put, patch,
delete, a request built with a write method). A new call fails here until it is shown to be a read and listed.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]

BOX_FILES = sorted(
    [*ROOT.glob("app/connectors/sources/box/**/*.py"), ROOT / "app/ee/permission_sync/box.py"]
)
SHAREPOINT_FILES = sorted(
    [
        *ROOT.glob("app/connectors/sources/microsoft/sharepoint_online/*.py"),
        ROOT / "app/connectors/sources/microsoft/common/sharepoint_permission_scope.py",
        ROOT / "app/ee/permission_sync/sharepoint_online.py",
    ]
)
BOX_DATA_SOURCE = ROOT / "app/sources/external/box/box.py"
GRAPH_CLIENT = ROOT / "app/connectors/sources/microsoft/common/msgraph_client.py"

# BoxDataSource methods the Box code may call: reads of Box, and helpers that send nothing to Box.
BOX_READS = frozenset({
    "collaborations_get_file_collaborations",
    "collaborations_get_folder_collaborations",
    "downloads_get_download_file_url",
    "events_get_events",
    "files_get_file_by_id",
    "folders_get_folder_by_id",
    "folders_get_folder_items",
    "get_current_user",
    "groups_get_group_memberships",
    "groups_get_groups",
    "search_search_for_content",
    "shared_links_find_folder",
    "users_get_user_by_id",
    "users_get_user_me",
    "users_get_users",
})
BOX_HELPERS = frozenset({"close", "for_user", "get_client", "service_account_id", "start_run"})
# Box SDK manager methods a listed read may reach.
BOX_SDK_READ_PREFIXES = ("get_", "find_", "search_")

# MSGraphClient methods the SharePoint code may call. search_query is a POST to /search/query, which reads.
GRAPH_READS = frozenset({
    "get_all_user_groups",
    "get_all_users",
    "get_delta_response_sharepoint",
    "get_file_permission",
    "get_groups_delta_response",
    "get_signed_url",
    "get_user_status",
    "read_user",
    "search_query",
    "search_users",
})

HTTP_WRITES = frozenset({"post", "put", "patch", "delete"})
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE", "MERGE"})
SEND_CALLS = frozenset({"request", "stream", "build_request"})


def _public_methods(path: Path, class_name: str) -> dict[str, ast.AST]:
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return {
                f.name: f for f in node.body
                if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and not f.name.startswith("_")
            }
    raise AssertionError(f"{class_name} not found in {path}")


def _is_local_cache(receiver: ast.AST) -> bool:
    """A dict-like cache's put (the SharePoint folder picker's) stores in memory; it sends nothing."""
    text = ast.unparse(receiver)
    return text == "cache" or text.endswith("_cache")


def _through_raw_client(receiver: ast.AST) -> bool:
    """Whether a call's receiver is reached from ``get_client()``."""
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get_client"
        for node in ast.walk(receiver)
    )


def source_writes(source: str, name: str, client_methods: frozenset[str], allowed: frozenset[str]) -> list[str]:
    """Every call in ``source`` that may write to the source system, as "name:line: call"."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "Method" \
                and node.attr in WRITE_METHODS:
            found.append(f"{name}:{node.lineno}: Method.{node.attr}")
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        attr, receiver = node.func.attr, node.func.value
        call = ast.unparse(node.func)
        if attr in client_methods and attr not in allowed:
            found.append(f"{name}:{node.lineno}: {call}")
        elif attr in HTTP_WRITES and not _is_local_cache(receiver):
            found.append(f"{name}:{node.lineno}: {call}")
        elif attr in SEND_CALLS and node.args and not (
            isinstance(node.args[0], ast.Constant) and str(node.args[0].value).upper() == "GET"
        ):
            found.append(f"{name}:{node.lineno}: {call}")
        elif attr != "create_client" and _through_raw_client(receiver):
            # The raw Box SDK client is only ever built here; its calls would pass by every check above.
            found.append(f"{name}:{node.lineno}: {call}")
    return found


def _box_methods() -> frozenset[str]:
    return frozenset(_public_methods(BOX_DATA_SOURCE, "BoxDataSource"))


def _graph_methods() -> frozenset[str]:
    return frozenset(_public_methods(GRAPH_CLIENT, "MSGraphClient"))


def _scan(files: list[Path], client_methods: frozenset[str], allowed: frozenset[str]) -> list[str]:
    return [
        hit for path in files
        for hit in source_writes(path.read_text(), str(path.relative_to(ROOT)), client_methods, allowed)
    ]


def box_sdk_calls(method: ast.AST) -> set[str]:
    """The Box SDK manager methods a BoxDataSource method calls (``manager.get_users(...)``)."""
    return {
        node.func.attr for node in ast.walk(method)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name) and node.func.value.id == "manager"
    }


class TestTheConnectorsOnlyRead:
    def test_the_scanned_files_exist(self) -> None:
        assert len(BOX_FILES) >= 8 and all(p.is_file() for p in BOX_FILES)
        assert len(SHAREPOINT_FILES) >= 8 and all(p.is_file() for p in SHAREPOINT_FILES)

    def test_box_sync_and_permission_sync_call_only_reads(self) -> None:
        assert _scan(BOX_FILES, _box_methods(), BOX_READS | BOX_HELPERS) == []

    def test_sharepoint_sync_and_permission_sync_call_only_reads(self) -> None:
        assert _scan(SHAREPOINT_FILES, _graph_methods(), GRAPH_READS) == []

    def test_every_listed_box_read_reaches_only_a_read_of_the_sdk(self) -> None:
        methods = _public_methods(BOX_DATA_SOURCE, "BoxDataSource")
        for name in sorted(BOX_READS - {"get_current_user"}):
            calls = box_sdk_calls(methods[name])
            assert calls, name
            assert all(call.startswith(BOX_SDK_READ_PREFIXES) for call in calls), (name, calls)

    def test_every_listed_name_is_still_a_method(self) -> None:
        assert BOX_READS | BOX_HELPERS <= _box_methods()
        assert GRAPH_READS <= _graph_methods()

    def test_the_box_setup_text_asks_for_no_write_scope(self) -> None:
        text = (ROOT / "app/connectors/sources/box/example.py").read_text().lower()
        assert "write all files" not in text and "read and write" not in text


class TestPlantedWritesAreCaught:
    """Negative controls: each planted write must fail the scan."""

    @pytest.mark.parametrize("source", [
        "async def f(ds):\n    await ds.files_delete_file_by_id('1')\n",
        "async def f(c):\n    await c.data_source.for_user('u').uploads_upload_file(attrs, file)\n",
        "async def f(ds):\n    await ds.folders_create_folder('x', parent)\n",
        "async def f(ds):\n    await ds.collaborations_create_collaboration(item, user, 'editor')\n",
        "async def f(ds):\n    await ds.shared_links_create_shared_link_for_file('1', link)\n",
        "async def f(ds):\n    await ds.webhooks_create_webhook(target, url, triggers)\n",
        "async def f(ds):\n    await ds.comments_create_comment('hi', item)\n",
        "async def f(ds):\n    await ds.metadata_create_file_metadata('1', 'global', 'p', {})\n",
        "async def f(ds):\n    await ds.files_copy_file('1', parent)\n",
        "async def f(client):\n    await client.get_client().files.delete_file_by_id('1')\n",
        "async def f(http):\n    await http.post('https://api.box.com/2.0/folders', json={})\n",
    ])
    def test_a_box_write(self, source: str) -> None:
        assert source_writes(source, "planted.py", _box_methods(), BOX_READS | BOX_HELPERS)

    @pytest.mark.parametrize("source", [
        "async def f(self):\n    await self.client.drives.by_drive_id('d').items.by_drive_item_id('i').patch(body)\n",
        "async def f(self):\n    await self.client.drives.by_drive_id('d').items.by_drive_item_id('i').delete()\n",
        "async def f(self):\n    await self.client.sites.by_site_id('s').lists.by_list_id('l').items.post(item)\n",
        "async def f(self):\n    await self.client.drives.by_drive_id('d').items.by_drive_item_id('i').content.put(b'x')\n",
        "async def f(self):\n    await self.client.drives.by_drive_id('d').items.by_drive_item_id('i').copy.post(body)\n",
        "async def f(self):\n    await self.client.drives.by_drive_id('d').items.by_drive_item_id('i').create_link.post(b)\n",
        "async def f(http, url):\n    await http.post(f'{url}/_api/web/lists', json={})\n",
        "async def f(http, url):\n    await http.request('MERGE', url)\n",
        "async def f(http, url):\n    async with http.stream('POST', url) as r:\n        pass\n",
        "def f(url):\n    return RequestInformation(Method.PATCH, url)\n",
        "async def f(self):\n    await self.msgraph_client.get_user_drive('u')\n",
    ])
    def test_a_graph_or_sharepoint_write(self, source: str) -> None:
        assert source_writes(source, "planted.py", _graph_methods(), GRAPH_READS)

    def test_a_read_named_box_method_that_writes(self) -> None:
        method = ast.parse(
            "async def files_get_x(self, file_id):\n"
            "    manager = getattr(await self._get_client(), 'files')\n"
            "    return await self._run(lambda: manager.delete_file_by_id(file_id))\n"
        ).body[0]
        assert not all(call.startswith(BOX_SDK_READ_PREFIXES) for call in box_sdk_calls(method))

    @pytest.mark.parametrize("source", [
        "async def f(self):\n    await self.client.sites.by_site_id('root').get()\n",
        "async def f(http, url):\n    await http.get(url)\n",
        "async def f(http, url):\n    await http.request('GET', url)\n",
        "def f(self, key, value):\n    self._picker_cache.put(key, value)\n",
        "async def f(ds):\n    await ds.for_user('u').folders_get_folder_items('0')\n",
    ])
    def test_a_read_passes(self, source: str) -> None:
        assert source_writes(source, "planted.py", _box_methods() | _graph_methods(),
                             BOX_READS | BOX_HELPERS | GRAPH_READS) == []
