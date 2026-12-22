"""The admin-route table matches the admin checks in the source.

``permissions/test_admin_routes.py`` proves each row of
``helper/admin_route_table.py`` refuses a member, but only the rows it is given.
A route that gains ``userAdminCheck`` (or a Python handler that gains an admin
check) without a row would never be called as a member, and a later change that
dropped its check would go unnoticed. These tests read the source and fail
until the table names every such route.

A Python handler whose admin check depends on what is asked for cannot be
tested with one "member is refused" request. Those are listed with their rule
in ``PYTHON_CONDITIONAL_ADMIN``, and ``helper/admin_route_conditional_table.py`` holds
the live cases ``permissions/test_conditional_admin_routes.py`` sends for each.
The tests in the second half fail until every such handler has cases, and
until those cases could not pass for the wrong reason.

A conditional handler whose difference cannot be seen on a running stack is
listed in ``PYTHON_CONDITIONAL_ADMIN_UNIT_ONLY`` with the unit test that checks
it; the tests here fail unless that test exists.

Source only, no stack, so they run on every pull request with the other helper
unit tests.
"""

from __future__ import annotations

import ast
import re
import sys
import textwrap
import time
from pathlib import Path

import pytest

from helper.admin_route_table import (
    AdminRoute,
    NotServed,
    ADMIN_BODIES,
    LISTED_NODE_ADMIN_ROUTES,
    NODE_ADMIN_ROUTES,
    NOT_SERVED,
    PYTHON_ADMIN_ROUTES,
    PYTHON_BEHIND_NODE_ADMIN,
    PYTHON_CONDITIONAL_ADMIN,
    SWITCHED_OFF,
    PYTHON_CONDITIONAL_ADMIN_UNIT_ONLY,
    PYTHON_LIVE_ACCESS_ONLY,
    NODE_REFUSAL_MESSAGE,
    SWITCHED_OFF,
)
from helper.admin_routes import (
    NODE_SRC,
    DiscoveredRoute,
    PYTHON_APP,
    admin_routes_in_file,
    discover_admin_routes,
    discover_admin_routes_in_source,
    node_routes,
    reader_differences,
    validated_after_admin,
    discover_python_admin_handlers,
    discover_python_routes,
    router_mounts,
    routes_serving,
    routes_serving_in_source,
)
from helper.admin_route_conditional_table import (
    ADMIN,
    AGENT_CREDENTIALS_ADMIN_ONLY,
    CALLERS,
    CONDITIONAL_ROUTES,
    CONNECTOR_SERVICE,
    DERIVED_KEYS,
    FRESH_KEYS,
    GATEWAY,
    MEMBER,
    REQUIRED_CASES,
    WORLD_GROUPS,
    WORLD_KEYS,
    Case,
    ConditionalRoute,
    fill,
    placeholders,
    whose,
)

pytestmark = pytest.mark.unit

# Guards against a parser that silently finds nothing: the source has well over
# this many of each today.
_MIN_NODE_ROUTES = 80
_MIN_PYTHON_HANDLERS = 40


def test_every_node_admin_route_has_a_row() -> None:
    found = {(r.method, r.path): r.source for r in discover_admin_routes()}
    assert len(found) >= _MIN_NODE_ROUTES, (
        f"Only {len(found)} admin routes were found in the Node source; the reader "
        "has probably stopped matching the router code."
    )
    listed = {r.key for r in NODE_ADMIN_ROUTES}
    missing = sorted(set(found) - listed)
    assert not missing, (
        "These Node routes require an org admin but are not in "
        "helper/admin_route_table.py, so no test checks that a member is refused:\n"
        + "\n".join(f"  {m} {p}  ({found[(m, p)]})" for m, p in missing)
    )
    stale = sorted(listed - set(found))
    assert not stale, (
        "These rows no longer match an admin-gated route in the source (renamed, "
        f"removed, or the admin check was dropped): {stale}"
    )


def test_every_python_admin_check_is_classified() -> None:
    found = discover_python_admin_handlers()
    assert len(found) >= _MIN_PYTHON_HANDLERS, (
        f"Only {len(found)} Python handlers with an admin check were found; the "
        "reader has probably stopped matching the route code."
    )
    tested = {r.handler for r in PYTHON_ADMIN_ROUTES}
    classified = (
        tested | PYTHON_BEHIND_NODE_ADMIN | set(PYTHON_CONDITIONAL_ADMIN) | set(PYTHON_CONDITIONAL_ADMIN_UNIT_ONLY)
    )
    missing = sorted(set(found) - classified)
    assert not missing, (
        "These Python handlers check for an org admin but are not in "
        "helper/admin_route_table.py. Add each to PYTHON_ADMIN_ROUTES if it refuses "
        "every member, or to PYTHON_CONDITIONAL_ADMIN with the reason if not:\n"
        + "\n".join(f"  {key}  ({found[key]})" for key in missing)
    )
    stale = sorted(classified - set(found))
    assert not stale, f"These rows name handlers with no admin check any more: {stale}"


def test_rows_are_complete() -> None:
    rows = NODE_ADMIN_ROUTES + PYTHON_ADMIN_ROUTES
    assert len({r.key for r in rows}) == len(rows), "a route is listed twice"
    no_reason = [r.id for r in rows if r.admin is None and not r.why_no_admin]
    assert not no_reason, f"rows that skip the admin call without saying why: {no_reason}"
    unknown = [r.id for r in rows if r.admin not in (None, "same", "invalid", "admin_body")]
    assert not unknown, f"rows with an unknown admin request kind: {unknown}"
    no_body = [r.id for r in rows if r.admin == "admin_body" and r.key not in ADMIN_BODIES]
    assert not no_body, f"rows that need an admin body but have none: {no_body}"


def test_a_malformed_admin_request_only_goes_where_a_validator_stops_it() -> None:
    """``invalid`` and ``same`` admin requests must not be able to write.

    An ``invalid`` request relies on a validator after the admin check to stop
    it. A ``same`` write relies on aiming at an id that does not exist, so its
    path must have one.
    """
    chains: dict[tuple[str, str], list[DiscoveredRoute]] = {}
    for route in discover_admin_routes():
        chains.setdefault((route.method, route.path), []).append(route)
    # A route this tree does not serve can write nothing, but its row must say why a stack refuses it (SWITCHED_OFF).
    unserved = [
        row.id for row in NODE_ADMIN_ROUTES
        if row.key not in chains and not any(row.path.startswith(rule.path_prefix) for rule in SWITCHED_OFF)
    ]
    assert not unserved, f"These rows name routes the source does not serve: {unserved}"
    unguarded = [
        row.id for row in NODE_ADMIN_ROUTES
        if row.admin == "invalid" and row.key in chains and not validated_after_admin(row.method, row.path)
    ]
    assert not unguarded, (
        f"These rows send a malformed admin request, but nothing after the admin "
        f"check validates it, so it could be written: {unguarded}"
    )
    blind_writes = [
        row.id for row in NODE_ADMIN_ROUTES + PYTHON_ADMIN_ROUTES
        if row.admin == "same" and row.method != "GET" and ":" not in row.path
    ]
    assert not blind_writes, f"admin writes with no id to aim at: {blind_writes}"


def _unserved_problems(
    entries: tuple[NotServed, ...], rows: tuple[AdminRoute, ...], inventory: list[dict] | None = None,
) -> list[str]:
    """What is wrong with each ``NOT_SERVED`` entry: no reason, no row it takes out, or a route the tree still serves."""
    listed = {row.key for row in rows}
    problems = []
    for entry in entries:
        if not entry.why:
            problems.append(f"{entry.id}: says no reason")
        if entry.key not in listed:
            problems.append(f"{entry.id}: names no row of the table")
        if served := routes_serving(entry.method, entry.path, inventory):
            problems.append(f"{entry.id}: is served by {served}")
    return problems


def test_every_unserved_entry_takes_out_a_row_whose_route_is_not_served() -> None:
    # Taking a row out is safe only while nothing serves its route: one that is served, with or without an
    # admin check, keeps its row and its live test.
    assert not _unserved_problems(NOT_SERVED, LISTED_NODE_ADMIN_ROUTES), (
        "These NOT_SERVED entries no longer hold; remove each, or put its route back:\n  "
        + "\n  ".join(_unserved_problems(NOT_SERVED, LISTED_NODE_ADMIN_ROUTES))
    )


def test_an_unserved_entry_fails_while_the_inventory_lists_a_route_that_answers_it() -> None:
    inventory = [
        {"method": "PUT", "path": "/api/v1/settings/value", "middleware": ["authenticate", "userAdminCheck"]},
        {"method": "PATCH", "path": "/api/v1/settings/open", "middleware": []},  # served, its admin check dropped
        {"method": "DELETE", "path": "/api/v1/users/special", "middleware": ["userAdminCheck"]},
        {"method": "ALL", "path": "/api/v1/proxy/:rest", "middleware": []},
    ]
    rows = tuple(AdminRoute(method, path) for method, path in (
        ("PUT", "/api/v1/settings/value"), ("PATCH", "/api/v1/settings/open"), ("DELETE", "/api/v1/users/:id"),
        ("POST", "/api/v1/proxy/run"), ("POST", "/api/v1/settings/gone"), ("GET", "/api/v1/settings/gone")))
    entries = (
        NotServed("PUT", "/api/v1/settings/value", "replaced"),
        NotServed("PATCH", "/api/v1/settings/open", "replaced"),
        NotServed("DELETE", "/api/v1/users/:id", "replaced"),  # a fixed route the listed path covers
        NotServed("POST", "/api/v1/proxy/run", "replaced"),  # a route for every method
        NotServed("POST", "/api/v1/settings/gone", ""),
        NotServed("POST", "/api/v1/settings/never-listed", "replaced"),
        NotServed("GET", "/api/v1/settings/gone", "replaced"),  # the one entry that holds
    )
    assert _unserved_problems(entries, rows, inventory) == [
        "PUT /api/v1/settings/value: is served by ['PUT /api/v1/settings/value']",
        "PATCH /api/v1/settings/open: is served by ['PATCH /api/v1/settings/open']",
        "DELETE /api/v1/users/:id: is served by ['DELETE /api/v1/users/special']",
        "POST /api/v1/proxy/run: is served by ['ALL /api/v1/proxy/:rest']",
        "POST /api/v1/settings/gone: says no reason",
        "POST /api/v1/settings/never-listed: names no row of the table",
    ]


def test_admin_routes_are_read_from_the_inventory_with_their_middleware_chain() -> None:
    inventory = [
        {"method": "PUT", "path": "/api/v1/x", "middleware": ["authenticate", "requireScopes", "userAdminCheck", "validateRequest"]},
        {"method": "GET", "path": "/api/v1/x", "middleware": ["authenticate"]},
        {"method": "POST", "path": "/api/v1/platform", "middleware": ["platformAdminCheck"]},
    ]
    routes = {(r.method, r.path): r for r in discover_admin_routes(inventory)}
    assert set(routes) == {("PUT", "/api/v1/x"), ("POST", "/api/v1/platform")}
    assert routes[("PUT", "/api/v1/x")].before_admin == ("authenticate", "requireScopes")
    assert routes[("PUT", "/api/v1/x")].after_admin == ("validateRequest",)


def test_a_route_registered_twice_gives_each_admin_chain() -> None:
    inventory = [
        {"method": "GET", "path": "/api/v1/x", "middleware": ["<anonymous>", "authenticate", "userAdminCheck"]},
        {"method": "GET", "path": "/api/v1/x", "middleware": ["noStore", "authenticate", "userAdminCheck", "validateRequest"]},
    ]
    assert sorted((r.before_admin, r.after_admin) for r in discover_admin_routes(inventory)) == [
        (("<anonymous>", "authenticate"), ()),
        (("noStore", "authenticate"), ("validateRequest",)),
    ]


def test_the_inventory_lists_the_routes_the_admin_table_needs() -> None:
    routes = node_routes()
    assert len(routes) >= _MIN_NODE_ROUTES
    # "modes" is there only in a build served in modes that cannot run together (routes-of-this-build.ts BUILD_MODES).
    assert all({"method", "path", "middleware"} <= set(r) <= {"method", "path", "middleware", "modes"} for r in routes)


# The source reader is kept only as a cross-check of the inventory until it is deleted (#8323). Every admin route
# one finds and the other does not is listed with why (SOURCE_READER_DIFFERS, which a suite extension may add to),
# or is a NOT_SERVED row, which the inventory has shown is not served; anything else fails.


def test_the_source_reader_and_the_inventory_agree_on_admin_routes() -> None:
    problems = reader_differences(
        discover_admin_routes(), discover_admin_routes_in_source(), {entry.key for entry in NOT_SERVED})
    assert not problems, "\n".join(problems)


def _found(method: str, path: str, *after_admin: str, source: str = "node_routes.json") -> DiscoveredRoute:
    return DiscoveredRoute(method=method, path=path, source=source, before_admin=("authenticate",), after_admin=after_admin)


def test_a_listed_difference_whose_route_is_not_served_is_not_stale() -> None:
    """A build that drops a router lists its routes NOT_SERVED; the shared difference for one of them, which it cannot
    take out, must not then fail as gone."""
    differs = {("POST", "/api/v1/gone"): "variable path", ("POST", "/api/v1/kept"): "variable path"}
    kept = [_found("POST", "/api/v1/kept", "validateRequest")]

    assert reader_differences(kept, [], {("POST", "/api/v1/gone")}, differs) == []
    assert reader_differences(kept, [], set(), differs) == ["this listed difference is gone; remove it: POST /api/v1/gone"]


def test_the_readers_are_compared_on_every_chain_of_a_route() -> None:
    """The inventory keeps one entry per chain: a chain with no validator after the admin check is a disagreement even
    when the route's last chain has one."""
    inventory = [_found("PUT", "/api/v1/x"), _found("PUT", "/api/v1/x", "validateRequest")]
    source = [_found("PUT", "/api/v1/x", "ValidationMiddleware.validate", source="x.ts")]

    assert reader_differences(inventory, source, set(), {}) == [
        "the readers disagree on a validator after the admin check: PUT /api/v1/x"]
    assert reader_differences(inventory[1:], source, set(), {}) == []


def test_a_malformed_admin_request_must_be_validated_on_every_registration_of_its_route() -> None:
    """A route registered once with an admin check and a validator and once without either may hand an admin's
    malformed request to the second, which nothing validates."""
    guarded = {"method": "PUT", "path": "/api/v1/x", "middleware": ["authenticate", "userAdminCheck", "validateRequest"]}
    bare = {"method": "PUT", "path": "/api/v1/x", "middleware": ["authenticate"]}
    validated_bare = {"method": "PUT", "path": "/api/v1/x", "middleware": ["authenticate", "validateRequest"]}
    before_admin_only = {"method": "PUT", "path": "/api/v1/x", "middleware": ["validateRequest", "userAdminCheck"]}

    assert validated_after_admin("PUT", "/api/v1/x", [guarded]) is True
    assert validated_after_admin("PUT", "/api/v1/x", [guarded, bare]) is False
    assert validated_after_admin("PUT", "/api/v1/x", [guarded, validated_bare]) is True
    assert validated_after_admin("PUT", "/api/v1/x", [before_admin_only]) is False
    assert validated_after_admin("PUT", "/api/v1/x", []) is False


# Each tree serves the route it is checked for, in a way the reader cannot pin to one mount; what it cannot read
# must read as served. Every router here is mounted at /api/v1/other, and the second case also somewhere unread.
_MAY_SERVE = {
    "a root route of a router whose mount is unread": ("POST", "/api/v1/orgAuthConfig", """
        export function createOrgAuthRouter() {
          const router = Router();
          router.post('/', handler);
          return router;
        }
    """),
    "a router mounted at one read prefix and one unread one": ("PATCH", "/api/v1/settings/value", """
        export function createSettingsRouter() {
          const router = Router();
          router.patch('/value', handler);
          return router;
        }
        export function mount(app) {
          app.use('/api/v1/other', createSettingsRouter());
          app.use(settingsPrefix(), createSettingsRouter());
        }
    """),
    "a path given as a name that is not a string constant": ("PATCH", "/api/v1/settings/value", """
        export function createSettingsRouter() {
          const router = Router();
          const routePath = '/value';
          router.patch(routePath, handler);
          return router;
        }
    """),
    "a path given as a string constant": ("PATCH", "/api/v1/settings/value", """
        export const VALUE_PATH = '/settings/value';
        export function createSettingsRouter() {
          const router = Router();
          router.patch(VALUE_PATH, handler);
          return router;
        }
    """),
    "a route added by a helper outside any router factory": ("GET", "/api/v1/settings/value", """
        export function addValueRoute(router) {
          router.get('/value', handler);
        }
    """),
    "a route for every method": ("PUT", "/api/v1/settings/value", """
        export function createSettingsRouter() {
          const router = Router();
          router.all('/value', handler);
          return router;
        }
    """),
    "a fixed segment where the listed path has a parameter": ("DELETE", "/api/v1/users/:id", """
        export function createUserRouter() {
          const router = Router();
          router.delete('/users/special', handler);
          return router;
        }
    """),
    "a router mounted at a read prefix and at a double-quoted one": ("PATCH", "/api/v1/settings/value", """
        export function createSettingsRouter() {
          const router = Router();
          router.patch('/value', handler);
          return router;
        }
        export function mount(app) {
          app.use('/api/v1/other', createSettingsRouter());
          app.use("/api/v1/settings", createSettingsRouter());
        }
    """),
    "a path parameter where the route has a fixed segment": ("DELETE", "/api/v1/settings/value", """
        export function createSettingsRouter() {
          const router = Router();
          router.delete('/settings/:key', handler);
          return router;
        }
    """),
}


@pytest.mark.parametrize("case", sorted(_MAY_SERVE))
def test_what_the_source_reader_cannot_pin_to_a_mount_reads_as_served(tmp_path: Path, case: str) -> None:
    method, path, body = _MAY_SERVE[case]
    _write(tmp_path, "routes.ts", body)
    assert routes_serving_in_source(method, path, tmp_path) == [str(tmp_path / "routes.ts")]


def test_a_route_pinned_to_its_mounts_is_served_only_there(tmp_path: Path) -> None:
    _write(tmp_path, "app.ts", """
        this.app.use('/api/v1/settings', createSettingsRouter(container));
    """)
    _write(tmp_path, "routes.ts", """
        export function createSettingsRouter() {
          const router = Router();
          router.patch('/', handler);
          router.patch('/:key/value', handler);
          router.put(valuePath, handler);
          return router;
        }
    """)
    assert routes_serving_in_source("PATCH", "/api/v1/settings", tmp_path)
    assert routes_serving_in_source("PATCH", "/api/v1/settings/:id/value", tmp_path)
    assert not routes_serving_in_source("PATCH", "/api/v1/other", tmp_path)
    assert not routes_serving_in_source("PATCH", "/api/v1/settings/a/b/value", tmp_path)
    assert not routes_serving_in_source("GET", "/api/v1/settings", tmp_path)
    # A path the reader cannot read still sits under its router's mount.
    assert routes_serving_in_source("PUT", "/api/v1/settings/a/b", tmp_path)
    assert not routes_serving_in_source("PUT", "/api/v1/other/value", tmp_path)


def test_a_route_answers_a_path_in_any_case_and_a_get_route_answers_head(tmp_path: Path) -> None:
    """As Express dispatches: its routers ignore case, and a GET route serves HEAD."""
    inventory = [{"method": "GET", "path": "/api/v1/orgAuthConfig/authMethods", "middleware": []}]
    assert routes_serving("GET", "/api/v1/orgauthconfig/AUTHMETHODS", inventory) == ["GET /api/v1/orgAuthConfig/authMethods"]
    assert routes_serving("HEAD", "/api/v1/orgAuthConfig/authMethods", inventory) == ["GET /api/v1/orgAuthConfig/authMethods"]
    assert routes_serving("POST", "/api/v1/orgAuthConfig/authMethods", inventory) == []
    _write(tmp_path, "app.ts", """
        this.app.use('/api/v1/orgAuthConfig', createOrgAuthRouter(container));
    """)
    _write(tmp_path, "routes.ts", """
        export function createOrgAuthRouter() {
          const router = Router();
          router.get('/authMethods', handler);
          return router;
        }
    """)
    assert routes_serving_in_source("GET", "/api/v1/ORGAUTHCONFIG/authmethods", tmp_path)
    assert routes_serving_in_source("HEAD", "/api/v1/orgAuthConfig/authMethods", tmp_path)
    assert not routes_serving_in_source("POST", "/api/v1/orgAuthConfig/authMethods", tmp_path)


def test_a_router_mounted_on_a_mounted_router_is_pinned_to_the_joined_prefix(tmp_path: Path) -> None:
    _write(tmp_path, "app.ts", """
        this.app.use('/api/v1/org', createOrgRouter(container));
    """)
    _write(tmp_path, "routes.ts", """
        export function createOrgRouter() {
          const router = Router();
          router.use('/links', createLinkRouter(container));
          return router;
        }
        export function createLinkRouter() {
          const router = Router();
          router.patch('/:id', handler);
          return router;
        }
    """)
    assert routes_serving_in_source("PATCH", "/api/v1/org/links/:linkId", tmp_path)
    assert not routes_serving_in_source("PATCH", "/api/v1/settings/value", tmp_path)


def test_a_row_whose_route_is_gone_still_fails_unless_it_is_taken_out(monkeypatch: pytest.MonkeyPatch) -> None:
    gone = AdminRoute("PATCH", "/api/v1/configurationManager/no-such-route")
    monkeypatch.setattr(sys.modules[__name__], "NODE_ADMIN_ROUTES", NODE_ADMIN_ROUTES + (gone,))
    with pytest.raises(AssertionError, match="no-such-route"):
        test_every_node_admin_route_has_a_row()


def _write(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def test_the_python_route_reader_parses_only_files_with_a_route_decorator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "api").mkdir()
    _write(tmp_path, "api/routes.py", """
        @router.get("/items")
        async def list_items(): ...

        class Views:
            @  app.api.post( "/items/{item_id}" )
            def create(self): ...
    """)
    _write(tmp_path, "api/helpers.py", """
        def read(config):
            return config.get("key")
    """)
    # A file whose only route puts its path on the line after the opening parenthesis, as most handlers here do.
    _write(tmp_path, "api/split.py", """
        @router.delete(
            "/items/{item_id}",
            dependencies=[Depends(auth)],
        )
        async def delete_item(): ...
    """)
    parsed: list[str] = []
    real_parse = ast.parse

    def spy(source: str, *args: object, **kwargs: object) -> ast.AST:
        parsed.append(source)
        return real_parse(source, *args, **kwargs)

    monkeypatch.setattr(ast, "parse", spy)
    routes = discover_python_routes(tmp_path)
    assert not any("def read(config)" in source for source in parsed), "a file with no route decorator was parsed"
    assert len(parsed) == 2
    parsed.clear()
    # The prefilter skips a file without parsing it; it must not change the answer.
    assert routes == discover_python_routes(tmp_path, prefilter=False) == {
        "api/routes.py::list_items": "GET /items",
        "api/routes.py::create": "POST /items/{item_id}",
        "api/split.py::delete_item": "DELETE /items/{item_id}",
    }
    assert len(parsed) == 3


@pytest.mark.parametrize("source, route", [
    ("@(\n    router.get(\"/items\")\n)\nasync def handler(): ...\n", "GET /items"),
    ("@router. get(\"/items\")\nasync def handler(): ...\n", "GET /items"),
    ("@router \\\n    .post(\"/items\")\ndef handler(): ...\n", "POST /items"),
    ("@staticmethod\n@router.put(\n    \"/items/{item_id}\",\n)\nasync def handler(): ...\n", "PUT /items/{item_id}"),
    ("@router.delete(\n    # a comment\n    \"/items\"\n)\ndef handler(): ...\n", "DELETE /items"),
    ("@(router.get)(\"/items\")\ndef handler(): ...\n", "GET /items"),
    ("@(router.  # a comment\n    get)(\"/items\")\ndef handler(): ...\n", "GET /items"),
    ("@(router.get  # a comment\n)(\"/items\")\ndef handler(): ...\n", "GET /items"),
    ("if True:\n\f    @router.get(\"/items\")\n    def handler(): ...\n", "GET /items"),
    ("@router.\uff47\uff45\uff54(\"/items\")\ndef handler(): ...\n", "GET /items"),
    ("@(\n\"\"\"\ndef x\n\"\"\".join(['a']).get)('/a')\ndef handler(): pass\n", "GET /a"),
], ids=["parenthesised over lines", "space after the dot", "line continuation", "second of two", "comment inside",
        "parenthesised callee", "comment after the dot", "comment before the call", "form feed indent",
        "fullwidth method name", "def-like line inside a string"])
def test_the_prefilter_keeps_every_decorator_form_the_reader_accepts(tmp_path: Path, source: str, route: str) -> None:
    # One file per form, with no other decorator in it to make the file pass the prefilter by accident.
    (tmp_path / "routes.py").write_text(source)
    assert discover_python_routes(tmp_path) == discover_python_routes(tmp_path, prefilter=False) == {"routes.py::handler": route}


def test_the_prefilter_skips_a_file_whose_decorators_call_no_http_method(tmp_path: Path) -> None:
    from helper import admin_routes

    assert not admin_routes._may_declare_route('@staticmethod\ndef read(config):\n    return config.get("key")\n')
    assert not admin_routes._may_declare_route('def read(config):\n    return config.get("key")\n')


def test_the_prefilter_reads_a_file_once_however_many_decorator_lines_lead_nowhere() -> None:
    from helper import admin_routes

    # Lines that look like decorators (inside a string) with no def after them: a scan that restarts at each one is
    # quadratic, about 5 s here; one pass takes milliseconds.
    text = 'DOC = """\n' + "@entry\n" * 8000 + '"""\n'
    started = time.monotonic()
    assert not admin_routes._may_declare_route(text)
    assert time.monotonic() - started < 1.0


def test_the_python_reader_follows_only_this_module_s_functions(tmp_path: Path) -> None:
    (tmp_path / "routes.py").write_text(textwrap.dedent("""
        @router.get("/{agent_id}")
        async def get_agent(request):
            await is_request_admin(request)

        @router.delete("/{agent_id}")
        async def delete_agent(request):
            await services["graph_provider"].get_agent(request)

        async def _helper(request):
            await request.app.check_user_is_admin(request)

        @router.post("/{agent_id}/run")
        async def run_agent(request):
            await _helper(request)

        class Service:
            async def _check(self, request):
                await is_request_admin(request)

            @router.put("/{agent_id}")
            async def update(self, request):
                await self._check(request)
    """), encoding="utf-8")
    assert discover_python_admin_handlers(tmp_path) == {
        "routes.py::get_agent": "GET /{agent_id}",
        "routes.py::run_agent": "POST /{agent_id}/run",
        "routes.py::update": "PUT /{agent_id}",
    }


def test_the_reader_finds_inline_and_router_wide_admin_checks(tmp_path: Path) -> None:
    source = _write(tmp_path, "sample.routes.ts", """
        export function createSampleRouter(container: Container) {
          const router = Router();
          // router.get('/commented', userAdminCheck, handler)
          router.get('/open', authMiddleware.authenticate, handler);
          router.post(
            '/gated/:id',
            authMiddleware.authenticate,
            ValidationMiddleware.validate(schema),
            userAdminCheck,
            (req, res, next) => controller.go(req, res, next),
          );
          router.use(userAdminCheck);
          router.delete('/after-use', (req, res) => res.json({ ok: 'a, b' }));
          return router;
        }
    """)
    routes = admin_routes_in_file(source, "/api/v1/sample")
    got = {(r.method, r.path): r.before_admin for r in routes}
    assert set(got) == {("POST", "/api/v1/sample/gated/:id"), ("DELETE", "/api/v1/sample/after-use")}
    assert got[("POST", "/api/v1/sample/gated/:id")] == (
        "authMiddleware.authenticate", "ValidationMiddleware.validate",
    )


def test_the_reader_finds_admin_checks_in_a_spread_list(tmp_path: Path) -> None:
    source = _write(tmp_path, "spread.routes.ts", """
        export function createSpreadRouter(container: Container) {
          const router = Router();
          const guard = [authMiddleware.authenticate, userAdminCheck];
          const open = [authMiddleware.authenticate];
          router.get('/gated', ...guard, handler);
          router.post('/checked/:id', ...guard, ValidationMiddleware.validate(schema), handler);
          router.get('/open', ...open, handler);
          return router;
        }
    """)
    routes = {(r.method, r.path): r for r in admin_routes_in_file(source, "/api/v1/spread")}
    assert set(routes) == {("GET", "/api/v1/spread/gated"), ("POST", "/api/v1/spread/checked/:id")}
    assert routes[("POST", "/api/v1/spread/checked/:id")].after_admin == ("ValidationMiddleware.validate",)


@pytest.mark.parametrize("guard", [
    "router.use(authMiddleware.authenticate, ValidationMiddleware.validate(schema), userAdminCheck);",
    "const adminGuard = [authMiddleware.authenticate, ValidationMiddleware.validate(schema), userAdminCheck];\n"
    "          router.use(...adminGuard);",
], ids=["inline", "spread"])
def test_middleware_ahead_of_a_router_wide_admin_check_runs_before_it(tmp_path: Path, guard: str) -> None:
    source = _write(tmp_path, "use.routes.ts", f"""
        export function createUseRouter(container: Container) {{
          const router = Router();
          {guard}
          router.get('/after', handler);
          return router;
        }}
    """)
    routes = admin_routes_in_file(source, "/api/v1/use")
    assert [(r.method, r.path, r.before_admin) for r in routes] == [
        ("GET", "/api/v1/use/after", ("authMiddleware.authenticate", "ValidationMiddleware.validate")),
    ]


def test_a_router_mounted_outside_app_ts_is_found(tmp_path: Path) -> None:
    _write(tmp_path, "app.ts", """
        // Routers come from `./modules/*` through the barrel.
        this.app.use('/api/v1/main', createMainRouter(container));
    """)
    (tmp_path / "feature").mkdir()
    _write(tmp_path, "feature/boot.ts", """
        /**
         *   app.use('/api/v1/quoted', createFeatureRouter(container))
         */
        export function mountRoutes(app) {
          app.use('/api/v1/feature', createFeatureRouter(container));
        }
    """)
    assert router_mounts(tmp_path) == {
        "createMainRouter": {"/api/v1/main"},
        "createFeatureRouter": {"/api/v1/feature"},
    }


def test_a_factory_handed_to_serve_with_replaces_the_routes_module_s_own(tmp_path: Path) -> None:
    (tmp_path / "settings").mkdir()
    (tmp_path / "extra").mkdir()
    _write(tmp_path, "settings/routes.ts", """
        export const SETTINGS_MOUNT = '/api/v1/settings';
        export function createSettingsRouter() {
          const router = Router();
          router.put('/value', userAdminCheck, ValidationMiddleware.validate(schema), handler);
          return router;
        }
        let factory = createSettingsRouter;
        export function serveSettingsWith(next) { factory = next; }
    """)
    _write(tmp_path, "settings/index.ts", """
        import { SETTINGS_MOUNT } from './routes';
        export function register(ctx) { ctx.useRouter(SETTINGS_MOUNT, router); }
    """)
    _write(tmp_path, "extra/routes.ts", """
        export function createExtraSettingsRouter() {
          const router = Router();
          router.put('/value', userAdminCheck, recordChange, handler);
          return router;
        }
    """)
    _write(tmp_path, "extra/index.ts", """
        import { serveSettingsWith } from '../settings/routes';
        import { createExtraSettingsRouter } from './routes';
        export function register() { serveSettingsWith(createExtraSettingsRouter); }
    """)
    routes = discover_admin_routes_in_source(tmp_path)
    assert [(r.method, r.path, r.source.endswith("extra/routes.ts"), r.after_admin) for r in routes] == [
        ("PUT", "/api/v1/settings/value", True, ("recordChange",)),
    ]


def test_a_router_handed_through_a_switch_is_found_at_its_prefix(tmp_path: Path) -> None:
    _write(tmp_path, "app.ts", """
        export const SWITCHED_PREFIX = '/api/v1/switched';
        this.app.use(
          SWITCHED_PREFIX,
          whenHarnessSwitchedOn(createSwitchedRouter(this.container)),
        );
        this.app.use('/api/v1/twice', wrap(other(createNestedRouter(container))));
    """)
    assert router_mounts(tmp_path) == {"createSwitchedRouter": {"/api/v1/switched"}}


def test_a_router_built_on_first_use_is_found_at_its_prefix(tmp_path: Path) -> None:
    _write(tmp_path, "boot.ts", """
        export function mountRoutes(app, container) {
          app.use(
            '/api/v1/lazy',
            lazy(() => createLazyRouter(container)),
          );
        }
    """)
    assert router_mounts(tmp_path) == {"createLazyRouter": {"/api/v1/lazy"}}


def _conditional_rows() -> dict[str, ConditionalRoute]:
    return {route.handler: route for route in CONDITIONAL_ROUTES}


def test_every_conditional_admin_handler_has_live_cases() -> None:
    rows = _conditional_rows()
    assert len(rows) == len(CONDITIONAL_ROUTES), "a handler has two rows of live cases"
    missing = sorted(set(PYTHON_CONDITIONAL_ADMIN) - set(rows))
    assert not missing, (
        "These handlers are in PYTHON_CONDITIONAL_ADMIN but have no row in "
        "helper/admin_route_conditional_table.py, so nothing checks on a running stack "
        "that they enforce their rule:\n"
        + "\n".join(f"  {key}  ({PYTHON_CONDITIONAL_ADMIN[key]})" for key in missing)
    )
    stale = sorted(set(rows) - set(PYTHON_CONDITIONAL_ADMIN) - set(PYTHON_LIVE_ACCESS_ONLY))
    assert not stale, f"These rows of live cases name handlers that are no longer conditional: {stale}"
    empty = sorted(key for key, route in rows.items() if not route.cases)
    assert not empty, f"These rows have no cases: {empty}"


def test_the_agent_credential_rows_follow_the_edition_config() -> None:
    """Their creator case turns on the edition's setting; a renamed setting would quietly read as off."""
    text = (PYTHON_APP / "edition_config.py").read_text(encoding="utf-8")
    live = re.findall(r"^agent_credentials_admin_only\s*=\s*(True|False)\b", text, re.MULTILINE)
    assert len(live) == 1, "edition_config.py should set agent_credentials_admin_only once"
    assert AGENT_CREDENTIALS_ADMIN_ONLY is (live[0] == "True")


def test_each_conditional_row_calls_the_route_its_handler_serves() -> None:
    """The gateway may serve a handler under a longer path; the end of it must match. A
    row the gateway serves under another path names the one it forwards to, which the
    gateway's source must call. Some rows name a handler with no admin check of its own,
    so every route is looked up."""
    served = discover_python_routes()
    node_source = "\n".join(path.read_text(encoding="utf-8") for path in NODE_SRC.rglob("*.ts"))
    wrong = []
    for handler, route in _conditional_rows().items():
        method, _, path = served[handler].partition(" ")
        ending = re.sub(r"\\\{\w+\\\}", "[^/]+", re.escape(path.removeprefix("/api/v1"))) + "$"
        called = re.sub(r"\{\w+\}", "x", route.forwards_to or route.path)
        forwarded = route.forwards_to.split("{", 1)[0].rstrip("/")
        if forwarded and forwarded not in node_source:
            wrong.append(f"{handler}: the gateway's source never calls {forwarded}")
        if route.method != method or not re.search(ending, called):
            wrong.append(f"{handler} serves {served[handler]}; its row calls {route.id}")
    assert not wrong, "Rows that call a different route than the handler they name:\n  " + "\n  ".join(wrong)


def _every_case() -> list[tuple[ConditionalRoute, Case]]:
    return [(route, case) for route in CONDITIONAL_ROUTES for case in route.cases]


def test_conditional_cases_are_well_formed() -> None:
    twice = sorted(
        route.id for route in CONDITIONAL_ROUTES
        if len({case.id for case in route.cases}) != len(route.cases)
    )
    assert not twice, f"rows with the same (target, caller) case twice: {twice}"
    strangers = sorted({case.caller for _, case in _every_case()} - CALLERS)
    assert not strangers, f"cases with an unknown caller: {strangers}"
    elsewhere = sorted(r.id for r in CONDITIONAL_ROUTES if r.service not in (GATEWAY, CONNECTOR_SERVICE))
    assert not elsewhere, f"rows served by an unknown service: {elsewhere}"
    silent = sorted(
        f"{route.id} [{case.id}]" for route, case in _every_case()
        if not case.allowed and not case.words and not case.absent
    )
    assert not silent, f"refused cases that pin nothing about the refusal: {silent}"


def test_every_placeholder_is_something_the_test_world_holds() -> None:
    """A misspelt ``{key}`` would otherwise be sent as it is written."""
    owners = [group for group, keys in WORLD_GROUPS.items() for _ in keys]
    assert len(WORLD_KEYS) == len(owners), "a key belongs to two groups of the test world"
    assert not (WORLD_KEYS & (FRESH_KEYS | DERIVED_KEYS)), "a key is both made once and made fresh"
    known = WORLD_KEYS | FRESH_KEYS
    unknown = []
    for route, case in _every_case():
        used = placeholders([
            route.path, case.words, case.absent,
            route.params if case.params is None else case.params,
            route.body if case.body is None else case.body,
        ])
        problems = sorted(used - known - DERIVED_KEYS)
        if used & DERIVED_KEYS and case.target not in known:
            problems.append(f"target {case.target}")
        if "target_name" in used and f"{case.target}_name" not in known:
            problems.append(f"{case.target}_name")
        if problems:
            unknown.append(f"{route.id} [{case.id}]: {problems}")
    assert not unknown, "Cases that use something the test world does not hold:\n  " + "\n  ".join(unknown)


def _told_apart(allowed: Case, refused: Case) -> bool:
    """Could one reply satisfy both? Not if the statuses differ, or one case
    requires what the other forbids."""
    if allowed.status != refused.status:
        return True
    return bool(
        (refused.words and refused.words in allowed.absent)
        or (allowed.words and allowed.words in refused.absent)
    )


def test_no_conditional_case_can_pass_for_the_wrong_reason() -> None:
    """A member's 404, or a list without the connector in it, is also what a
    missing target gives. So a refusal that could mean "not there" needs an
    allowed case on the same target, and no reply may satisfy both."""
    problems = []
    for route in CONDITIONAL_ROUTES:
        allowed = [case for case in route.cases if case.allowed]
        refused = [case for case in route.cases if not case.allowed]
        if route.same_for_everyone:
            by_caller = {case.caller: (case.status, case.words, case.absent) for case in allowed}
            if refused or by_caller.get(MEMBER) is None or by_caller.get(MEMBER) != by_caller.get(ADMIN):
                problems.append(
                    f"{route.id} is marked the same for everyone, so it needs a member case and "
                    "an admin case that expect the same reply, and no refusal"
                )
            continue
        if not allowed or not refused:
            problems.append(f"{route.id} needs a refused case and an allowed one")
        for case in refused:
            could_be_missing = case.status == 404 or case.status < 300
            if could_be_missing and not any(a.target == case.target for a in allowed):
                problems.append(
                    f"{route.id} [{case.id}] would pass if {case.target!r} did not exist: "
                    "no allowed case uses the same target"
                )
            problems.extend(
                f"{route.id}: one reply could satisfy both [{case.id}] and [{a.id}]"
                for a in allowed if not _told_apart(a, case)
            )
    assert not problems, "\n".join(problems)


def test_live_access_only_routes_have_live_cases_and_no_admin_check() -> None:
    rows = _conditional_rows()
    no_row = sorted(set(PYTHON_LIVE_ACCESS_ONLY) - set(rows))
    assert not no_row, f"PYTHON_LIVE_ACCESS_ONLY names handlers with no row of live cases: {no_row}"
    gated = sorted(set(PYTHON_LIVE_ACCESS_ONLY) & set(discover_python_admin_handlers()))
    assert not gated, f"These now check for an admin; move them to PYTHON_CONDITIONAL_ADMIN: {gated}"
    assert all(PYTHON_LIVE_ACCESS_ONLY.values()), "every PYTHON_LIVE_ACCESS_ONLY entry says why"


def test_connector_rules_cover_every_kind_of_caller() -> None:
    """Whose connector it is and who is asking decide these rules, so each
    combination the rule tells apart needs its own case."""
    rows = _conditional_rows()
    gaps = []
    for handler, rule in PYTHON_CONDITIONAL_ADMIN.items():
        required = REQUIRED_CASES.get(rule)
        if required is None:
            continue
        covered = {(whose(case.target), case.caller, case.allowed) for case in rows[handler].cases}
        gaps.extend(f"{handler} ({rule}): no case for {miss}" for miss in sorted(required - covered))
    assert not gaps, "\n".join(gaps)
    unused = sorted(set(REQUIRED_CASES) - set(PYTHON_CONDITIONAL_ADMIN.values()))
    assert not unused, f"REQUIRED_CASES names rules no handler has any more: {unused}"


def test_the_test_world_can_make_every_group() -> None:
    from helper.admin_route_conditional_world import World  # noqa: PLC0415 - only this test needs it

    missing = sorted(g for g in WORLD_GROUPS if not callable(getattr(World, f"_build_{g}", None)))
    assert not missing, f"groups of the test world with nothing to make them: {missing}"


def test_placeholders_are_found_and_filled_at_any_depth() -> None:
    value = {"a": "{one}/x", "b": [{"c": ("{two}", 3)}], "d": None}
    assert placeholders(value) == {"one", "two"}
    assert fill(value, str.upper) == {"a": "ONE/x", "b": [{"c": ("TWO", 3)}], "d": None}


def test_each_router_in_a_file_gets_its_own_prefix(tmp_path: Path) -> None:
    _write(tmp_path, "app.ts", """
        export const OTHER_PATH = '/api/v1/other';
        app.use('/api/v1/first', createFirstRouter(container));
        app.use(OTHER_PATH, createSecondRouter(container));
    """)
    _write(tmp_path, "two.routes.ts", """
        export function createFirstRouter(container: Container) {
          const router = Router();
          router.get('/:id', userAdminCheck, handler);
          return router;
        }

        export function createSecondRouter(container: Container) {
          const router = Router();
          router.put('/:id', userAdminCheck, handler);
          return router;
        }
    """)
    assert {(r.method, r.path) for r in discover_admin_routes_in_source(tmp_path)} == {
        ("GET", "/api/v1/first/:id"), ("PUT", "/api/v1/other/:id"),
    }


@pytest.mark.parametrize("mount", [
    "app.use(somePath(), createGatedRouter(container));",  # not a literal or a constant
    "app.use(TWO_VALUES, createGatedRouter(container));",  # a constant with two values
], ids=["call", "ambiguous-constant"])
def test_an_admin_router_whose_prefix_cannot_be_read_is_named(tmp_path: Path, mount: str) -> None:
    _write(tmp_path, "app.ts", f"""
        app.use('/api/v1/open', createOpenRouter(container));
        {mount}
    """)
    _write(tmp_path, "a.ts", "export const TWO_VALUES = '/api/v1/a';\n")
    _write(tmp_path, "b.ts", "export const TWO_VALUES = '/api/v1/b';\n")
    # The router with no admin check needs no prefix; only the gated one is reported.
    _write(tmp_path, "mixed.routes.ts", """
        export function createOpenRouter(container: Container) {
          const router = Router();
          router.get('/', handler);
          return router;
        }

        export function createGatedRouter(container: Container) {
          const router = Router();
          router.delete('/:id', userAdminCheck, handler);
          return router;
        }
    """)
    with pytest.raises(AssertionError, match=r"mixed\.routes\.ts \(createGatedRouter\)"):
        discover_admin_routes_in_source(tmp_path)


_REPO = Path(__file__).resolve().parents[2]
_UNIT_TESTS = "backend/python/tests/unit/"


def _defines(source: Path, names: list[str]) -> bool:
    """Whether ``source`` defines the test ``names`` point at: a top-level test function, or a test class's method."""
    nodes: list[ast.stmt] = ast.parse(source.read_text(encoding="utf-8-sig")).body
    for depth, name in enumerate(names):
        last = depth == len(names) - 1
        kinds = (ast.FunctionDef, ast.AsyncFunctionDef) if last else (ast.ClassDef,)
        found = next((n for n in nodes if isinstance(n, kinds) and n.name == name), None)
        # The backend's pytest.ini collects python_functions = test_* and python_classes = Test*.
        if found is None or not name.startswith("test_" if last else "Test"):
            return False
        nodes = found.body
    return bool(names)


def _unit_test_problem(node_id: str, root: Path = _REPO) -> str | None:
    path, _, rest = node_id.partition("::")
    if not path.startswith(_UNIT_TESTS) or not path.endswith(".py") or not rest:
        return f"{node_id!r} is not a test under {_UNIT_TESTS} written file::test or file::TestClass::test"
    source = root / path
    if not source.is_file():
        return f"{path} does not exist"
    if not _defines(source, rest.split("::")):
        return f"{path} defines no {rest}"
    return None


def test_every_unit_only_handler_names_a_unit_test_that_exists() -> None:
    problems = [
        f"{handler}: {problem}" for handler, (_, _, node_id) in PYTHON_CONDITIONAL_ADMIN_UNIT_ONLY.items()
        if (problem := _unit_test_problem(node_id))
    ]
    assert not problems, (
        "PYTHON_CONDITIONAL_ADMIN_UNIT_ONLY names unit tests that are not there, so nothing checks "
        "these handlers:\n  " + "\n  ".join(problems)
    )


def test_a_unit_only_handler_is_classified_once() -> None:
    elsewhere = (
        {r.handler for r in PYTHON_ADMIN_ROUTES} | PYTHON_BEHIND_NODE_ADMIN | set(PYTHON_CONDITIONAL_ADMIN)
    )
    twice = sorted(set(PYTHON_CONDITIONAL_ADMIN_UNIT_ONLY) & elsewhere)
    assert not twice, f"These handlers are checked by unit test only and also classified elsewhere: {twice}"


def test_every_unit_only_handler_still_checks_for_an_admin() -> None:
    stale = sorted(set(PYTHON_CONDITIONAL_ADMIN_UNIT_ONLY) - set(discover_python_admin_handlers()))
    assert not stale, f"These unit-only entries name handlers with no admin check any more: {stale}"


def test_every_unit_only_handler_says_why() -> None:
    unsaid = sorted(
        handler for handler, reasons in PYTHON_CONDITIONAL_ADMIN_UNIT_ONLY.items()
        if len(reasons) != 3 or not all(isinstance(r, str) and r.strip() for r in reasons)
    )
    assert not unsaid, (
        "These unit-only entries do not give why the check is conditional, why it cannot be "
        f"checked live, and the unit test that checks it: {unsaid}"
    )


def test_the_unit_test_check_finds_only_tests_that_are_there(tmp_path: Path) -> None:
    (tmp_path / _UNIT_TESTS).mkdir(parents=True)
    _write(tmp_path, _UNIT_TESTS + "test_sample.py", """
        from other import test_imported

        def test_top():
            pass

        async def test_async():
            pass

        class TestGroup:
            def test_method(self):
                pass

            def testHiddenMethod(self):
                pass

        def testHidden():
            pass

        def helper():
            def test_nested():
                pass

        test_assigned = test_top
    """)
    sample = _UNIT_TESTS + "test_sample.py"
    for node_id in (f"{sample}::test_top", f"{sample}::test_async", f"{sample}::TestGroup::test_method"):
        assert _unit_test_problem(node_id, tmp_path) is None, node_id
    for node_id in (
        f"{sample}::test_missing", f"{sample}::test_imported", f"{sample}::test_nested",
        f"{sample}::test_assigned", f"{sample}::helper", f"{sample}::TestGroup::test_missing",
        f"{sample}::TestGroup", f"{sample}::test_top[param]", f"{sample}::",
        f"{sample}::testHidden", f"{sample}::TestGroup::testHiddenMethod",  # pytest does not collect these
        _UNIT_TESTS + "test_gone.py::test_top", "integration-tests/unit/test_x.py::test_top",
    ):
        assert _unit_test_problem(node_id, tmp_path) is not None, node_id


def test_an_admin_probe_of_the_sso_settings_skips_while_sso_is_not_licensed() -> None:
    """requireSamlAvailable answers the admin 403 after the admin check on a stack
    whose licence leaves SSO out; that is the feature being off, not a refusal."""
    # Every listed row: a build that does not serve these routes still keeps the rule for the table's rows.
    rows = [r for r in LISTED_NODE_ADMIN_ROUTES if r.path.endswith("/authConfig/sso")]
    assert {r.method for r in rows} == {"GET", "POST"}
    if not any(r in NODE_ADMIN_ROUTES for r in rows):
        return  # a build that serves neither route has no probe to skip, and may not have the source either
    source = (NODE_SRC / "ee/modules/auth/routes/saml.routes.ts").read_text(encoding="utf-8")
    not_available = re.search(r"SAML_NOT_AVAILABLE =\s*'([^']+)'", source)
    assert not_available, "SAML_NOT_AVAILABLE is no longer a plain string in saml.routes.ts"
    body = '{"error":{"message":"%s"}}' % not_available.group(1)
    for row in rows:
        assert any(rule.applies(row, 403, body) for rule in SWITCHED_OFF)
        # The admin check's own refusal still fails the probe.
        assert not any(rule.applies(row, 403, NODE_REFUSAL_MESSAGE) for rule in SWITCHED_OFF)
