"""Box and SharePoint sync and permission-sync code calls only read operations of the source.

An install may give these connectors read-only access, and the source's activity log must show no create, change,
move or delete. So every call these files make to the Box data source or the Graph client wrapper must be a named
read below, every Box read must reach a read of the Box SDK, and no file may send an HTTP write (post, put, patch,
delete, a request built with a write method). A new call fails here until it is shown to be a read and listed.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]

BOX_FILES = sorted(
    [
        *ROOT.glob("app/connectors/sources/box/**/*.py"),
        *ROOT.glob("app/connectors/sources/box_personal/**/*.py"),
        ROOT / "app/ee/permission_sync/box.py",
    ]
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
BOX_HELPERS = frozenset({"close", "for_user", "governor", "service_account_id", "start_run"})
# Box SDK manager methods a listed read may reach.
BOX_SDK_READ_PREFIXES = ("get_", "find_", "search_")

# MSGraphClient methods the SharePoint code may call. search_query is a POST to /search/query, which reads.
# The bodies of all of them are checked too (TestTheListsHoldOnlyReads): widening a list cannot admit a write.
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

# The one POST a listed Graph read sends, by method: it reads (as READ_ONLY_POSTS lets it through at run time).
GRAPH_READ_POSTS = {"search_query": "https://graph.microsoft.com/v1.0/search/query"}

HTTP_WRITES = frozenset({"post", "put", "patch", "delete"})
# Graph request builder segments that change something, whatever verb follows them.
GRAPH_WRITE_SEGMENTS = frozenset({
    "create_link", "invite", "copy", "subscriptions", "restore", "checkin", "checkout", "grant", "move",
    "create_upload_session", "assign_sensitivity_label", "permanent_delete",
})
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE", "MERGE"})
SEND_CALLS = frozenset({"request", "stream", "build_request", "Request", "RequestInformation"})
# Clients that would send around the read-only guard (app/sources/client/http/read_only.py) if built here.
UNGUARDED_CLIENTS = frozenset({"httpx.AsyncClient", "httpx.Client", "aiohttp.ClientSession", "requests.Session"})
# The only things the raw Box client holder may be asked for: building the SDK client, its read-only guard first, and
# the stored token it sends (Box Personal), which reach no network.
RAW_CLIENT_USES = frozenset({"create_client", "read_only", "get_access_token", "set_access_token"})
# Methods that call a data source read by its name (Box Personal's ``_call("users_get_user_me")``): the name must be a
# string, or a module constant holding one, that the read list allows; inside them a getattr of that name is the call.
DISPATCHERS = frozenset({"_call"})
# Receivers whose attribute fetched by name may be a request: a client, a data source, a session, an adapter.
CLIENT_LIKE = re.compile(r"client|data_source|\bds\b|session|adapter")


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


def _method_enum_names(tree: ast.AST) -> set[str]:
    """``Method`` and every name kiota's ``Method`` enum is imported as."""
    names = {"Method"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("kiota"):
            names |= {alias.asname or alias.name for alias in node.names if alias.name == "Method"}
    return names


def _reads_verb(node: ast.AST | None, enums: set[str]) -> bool:
    """Whether an HTTP verb argument is GET: the literal, or the kiota enum's GET."""
    if isinstance(node, ast.Constant):
        return str(node.value).upper() == "GET"
    return isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in enums \
        and node.attr == "GET"


def _verb_arg(node: ast.Call) -> ast.AST | None:
    for keyword in node.keywords:
        if keyword.arg in ("method", "http_method"):
            return keyword.value
    return node.args[0] if node.args else None


def _is_guarded_graph_client(node: ast.Call) -> bool:
    """``GraphServiceClient(request_adapter=credential_graph_adapter(..., read_only=...))``."""
    adapter = next((k.value for k in node.keywords if k.arg == "request_adapter"), None)
    return isinstance(adapter, ast.Call) and any(
        k.arg == "read_only" and not (isinstance(k.value, ast.Constant) and k.value.value is None)
        for k in adapter.keywords
    )


def source_writes(source: str, name: str, client_methods: frozenset[str], allowed: frozenset[str]) -> list[str]:
    """Every expression in ``source`` that may write to the source system, as "name:line: expression".

    Called or not: a write method passed along uncalled (to a read helper, ``functools.partial``) is as much a write.
    """
    tree = ast.parse(source)
    enums = _method_enum_names(tree)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    found: list[str] = []
    constants = {
        target.id: node.value.value for node in tree.body if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
        for target in node.targets if isinstance(target, ast.Name)
    }

    def in_dispatcher(node: ast.AST) -> bool:
        while (node := parents.get(node)) is not None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return node.name in DISPATCHERS
        return False

    def dispatched_name(arg: ast.AST | None) -> str | None:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return arg.value
        return constants.get(arg.id) if isinstance(arg, ast.Name) else None

    def hit(node: ast.AST) -> None:
        found.append(f"{name}:{node.lineno}: {ast.unparse(node)[:120]}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in enums and node.attr != "GET":
                hit(node)
            elif node.attr == "get_client":
                # The raw Box SDK client holder: its calls would pass by every check here.
                call = parents.get(node)
                use = parents.get(call) if isinstance(call, ast.Call) else None
                if not (isinstance(use, ast.Attribute) and use.attr in RAW_CLIENT_USES) and not (
                    # BoxDataSource.close: getattr(holder.get_client(), "close", None)
                    isinstance(use, ast.Call) and ast.unparse(use.func) == "getattr" and len(use.args) >= 2
                    and isinstance(use.args[1], ast.Constant) and use.args[1].value == "close"
                ):
                    hit(node)
            elif node.attr in client_methods and node.attr not in allowed:
                hit(node)
            elif node.attr in HTTP_WRITES and not _is_local_cache(node.value):
                hit(node)
            elif node.attr in GRAPH_WRITE_SEGMENTS and isinstance(node.value, (ast.Call, ast.Attribute)) \
                    and "client" in ast.unparse(node.value):
                hit(node)
            elif node.attr == "http_method" and isinstance(parents.get(node), ast.Assign) \
                    and not _reads_verb(parents[node].value, enums):
                hit(parents[node])
        elif isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id in enums:
            hit(node)
        elif isinstance(node, ast.Constant) and node.value in client_methods and node.value not in allowed:
            # A write named in a string reaches the client by name: methodcaller, vars(type(ds))[...], a table.
            hit(node)
        elif isinstance(node, ast.Call):
            func = ast.unparse(node.func)
            short = func.rsplit(".", 1)[-1]
            if short in DISPATCHERS and not isinstance(node.func, ast.Name):
                name_arg = node.args[0] if node.args else None
                if dispatched_name(name_arg) not in allowed:
                    hit(node)
            if func == "getattr" and len(node.args) >= 2:
                attr = node.args[1]
                called = isinstance(parents.get(node), ast.Call) and parents[node].func is node
                # Kept and called later (fn = getattr(ds, name); fn()) is as much a call as one made at once. A field
                # read with a default on something that is not a client (getattr(obj, key, None)) is not.
                if (not isinstance(attr, ast.Constant) and not in_dispatcher(node) and (
                    called or len(node.args) == 2 or CLIENT_LIKE.search(ast.unparse(node.args[0]))
                )) or (
                    isinstance(attr, ast.Constant) and (
                    attr.value in HTTP_WRITES | GRAPH_WRITE_SEGMENTS
                    or (attr.value in client_methods and attr.value not in allowed)
                )):
                    hit(node)
            elif short in SEND_CALLS and (node.args or node.keywords) and not _reads_verb(_verb_arg(node), enums):
                hit(node)
            elif func in UNGUARDED_CLIENTS or func.startswith("requests."):
                hit(node)
            elif short == "GraphServiceClient" and not _is_guarded_graph_client(node):
                hit(node)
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
        # Box Personal reads Box too: its files are held to the same reads.
        assert ROOT / "app/connectors/sources/box_personal/connector.py" in BOX_FILES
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

    def test_the_box_setup_text_says_the_write_scope_is_for_downloads_only(self) -> None:
        """Box ties downloading file content to Write all files and folders; the guard refuses every write."""
        text = (ROOT / "app/connectors/sources/box/example.py").read_text().lower()
        assert "write all files and folders to download" in text and "refuses every write" in text


def helper_writes(method: ast.AST, name: str) -> list[str]:
    """What a listed BoxDataSource helper does that is not a read: a Box SDK call other than a read, or a write."""
    calls = sorted(c for c in box_sdk_calls(method) if not c.startswith(BOX_SDK_READ_PREFIXES))
    return calls + source_writes(ast.unparse(method), name, frozenset(), frozenset())


def graph_read_writes(method: ast.AST, name: str) -> list[str]:
    """What a listed MSGraphClient read sends that is not a read; its one listed POST (GRAPH_READ_POSTS) aside."""
    source = ast.unparse(method)
    allowed_lines = {
        node.lineno for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("RequestInformation") and len(node.args) == 2
        and ast.unparse(node.args[0]).endswith("Method.POST")
        and isinstance(node.args[1], ast.Constant) and node.args[1].value == GRAPH_READ_POSTS.get(name)
    }
    return [hit for hit in source_writes(source, name, frozenset(), frozenset())
            if int(hit.split(":")[1]) not in allowed_lines]


class TestTheListsHoldOnlyReads:
    def test_every_box_helper_reads_or_sends_nothing(self) -> None:
        methods = _public_methods(BOX_DATA_SOURCE, "BoxDataSource")
        assert {name: helper_writes(methods[name], name) for name in sorted(BOX_HELPERS)} == dict.fromkeys(
            sorted(BOX_HELPERS), []
        )

    def test_every_listed_graph_read_sends_only_reads(self) -> None:
        methods = _public_methods(GRAPH_CLIENT, "MSGraphClient")
        assert {name: graph_read_writes(methods[name], name) for name in sorted(GRAPH_READS)} == dict.fromkeys(
            sorted(GRAPH_READS), []
        )

    def test_the_listed_post_is_still_there(self) -> None:
        source = ast.unparse(_public_methods(GRAPH_CLIENT, "MSGraphClient")["search_query"])
        assert GRAPH_READ_POSTS["search_query"] in source

    @pytest.mark.parametrize("body", [
        "def close(self):\n    manager = self.client.files\n    manager.delete_file_by_id('1')\n",
        "def start_run(self):\n    self.http.post('https://api.box.com/2.0/folders')\n",
        "def for_user(self, u):\n    return getattr(self.client, self.verb)(u)\n",
    ])
    def test_a_helper_that_writes_is_caught(self, body: str) -> None:
        method = ast.parse(body).body[0]
        assert helper_writes(method, method.name)

    @pytest.mark.parametrize("body", [
        "async def read_user(self, u):\n    return await self.client.users.by_user_id(u).patch(body)\n",
        "async def search_query(self):\n    ri = RequestInformation(Method.POST, 'https://graph.microsoft.com/v1.0/sites')\n",
        "async def search_query(self):\n    ri = RequestInformation(Method.DELETE, 'https://graph.microsoft.com/v1.0/search/query')\n",
        "async def get_signed_url(self, d, i):\n    return await self.client.drives.by_drive_id(d).items.by_drive_item_id(i)"
        ".create_link.post(b)\n",
    ])
    def test_a_graph_read_that_writes_is_caught(self, body: str) -> None:
        method = ast.parse(body).body[0]
        assert graph_read_writes(method, method.name)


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
        "async def f(ds):\n    await getattr(ds, 'files_delete_file_by_id')('1')\n",
        "async def f(ds):\n    raw = await ds.get_client()\n    await raw.files.delete_file_by_id('1')\n",
        "async def f(ds):\n    raw = await ds.get_client()\n    await raw.shared_links_files.add_share_link_to_file('1', 'l')\n",
        "async def f(ds):\n    await ds.files_update_file_by_id('1', shared_link={'access': 'open'})\n",
        "async def f(self, ds):\n    await self._call(ds.files_delete_file_by_id, '1')\n",
        "async def f(ds, name):\n    await getattr(ds, name)('1')\n",
        "def f():\n    return requests.Session()\n",
        "async def f(self):\n    await self._call('files_delete_file_by_id', '1')\n",
        "NAME = 'files_delete_file_by_id'\nasync def f(self):\n    await self._call(NAME, '1')\n",
        "async def f(self, name):\n    await self._call(name, '1')\n",
        "async def f(self, ds, name):\n    await getattr(ds, name)('1')\n    await self._call('users_get_user_me')\n",
        "async def f(self):\n    await self._call(self._PLANTED, '1')\n",
        "async def f(self, ds, name):\n    fn = getattr(ds, name)\n    await fn('1')\n",
        "async def f(ds):\n    await operator.methodcaller('files_delete_file_by_id', '1')(ds)\n",
        "async def f(ds):\n    await vars(type(ds))['files_delete_file_by_id'](ds, '1')\n",
    ], ids=["getattr", "raw client in a variable", "raw shared link", "update sets a shared link",
            "listed name passed uncalled", "getattr of a name", "a session of its own", "dispatched write",
            "dispatched write by constant", "dispatched unknown name", "getattr of a name outside the dispatcher",
            "dispatched attribute", "getattr kept and called later", "methodcaller", "vars of the class"])
    def test_a_box_write_in_the_forms_qa_found(self, source: str) -> None:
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

    @pytest.mark.parametrize("source", [
        "async def f(self):\n    await self._graph_read(self.client.drives.by_drive_id('d').items.by_drive_item_id('i')"
        ".delete)\n",
        "async def f(self, sub):\n    await self._graph_read(lambda: self.client.subscriptions.post(sub))\n",
        "import functools\nasync def f(self, b):\n    await self._graph_probe(functools.partial("
        "self.client.drives.by_drive_id('d').items.by_drive_item_id('i').patch, b))\n",
        "async def f(self, b):\n    await getattr(self.client.drives.by_drive_id('d').items.by_drive_item_id('i'), "
        "'patch')(b)\n",
        "async def f(self, b):\n    await self._graph_read(self.client.drives.by_drive_id('d').items"
        ".by_drive_item_id('i').create_link.post)\n",
        "from kiota_abstractions.method import Method as M\ndef f(ri):\n    ri.http_method = M.POST\n",
        "def f(ri):\n    ri.http_method = Method['POST']\n",
        "async def f(self, ri, verb):\n    ri.http_method = verb\n    await self.client.request_adapter.send_async("
        "request_info=ri, parsable_factory=None, error_map={})\n",
        "import httpx\nasync def f(c, url):\n    await c.send(httpx.Request('POST', url))\n",
        "async def f(s, u):\n    await s.request(method='POST', url=u)\n",
        "import requests\ndef f(u):\n    requests.post(u)\n",
        "import httpx\nasync def f(u):\n    async with httpx.AsyncClient() as c:\n        await c.get(u)\n",
        "async def f(c, u):\n    await c.request('post', u)\n",
        "def f(cred):\n    return GraphServiceClient(request_adapter=credential_graph_adapter(cred))\n",
        "def f(cred):\n    return GraphServiceClient(request_adapter=credential_graph_adapter(cred, read_only=None))\n",
    ], ids=["uncalled write to the read helper", "change notification", "partial", "getattr", "sharing link uncalled",
            "aliased Method", "Method subscript", "verb in a variable", "httpx.Request", "method keyword",
            "requests.post", "a client of its own", "lowercase verb", "a Graph client without the guard", "a Graph client whose guard is None"])
    def test_a_graph_or_sharepoint_write_in_the_forms_qa_found(self, source: str) -> None:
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
