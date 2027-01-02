"""Find every route that checks for an org admin, by reading the source.

The admin-route suite keeps its own table of routes and how to call each one.
This module is what checks that table against the code: it reads the Express
routers under ``backend/nodejs/apps/src``, finds each route whose handler chain
includes an admin middleware (or that is registered after a
``router.use(<admin middleware>)``), and joins its path to the prefix the
router is mounted at, in ``app.ts`` or in a module that mounts routers on the
app itself. A new admin route that nobody added to the table then fails a test,
instead of shipping with no check that members are refused.

The Python services have no admin middleware: a handler calls a check such as
``_validate_admin_only`` or ``fetch_caller_role(...).is_admin`` itself, and
some only refuse members for certain inputs. So the Python side is found as
"every route handler that reaches an admin check", and the suite's table has
to say of each one whether it is admin-only (and tested) or conditional.

Reading source rather than an OpenAPI spec: the spec is written by hand and
does not mark which routes need an admin, so it cannot answer the question.
"""

from __future__ import annotations

import ast
import functools
import json
import re
import unicodedata
from dataclasses import dataclass, replace
from pathlib import Path

from helper import suite_extensions

REPO = Path(__file__).resolve().parents[2]
NODE_SRC = REPO / "backend" / "nodejs" / "apps" / "src"
PYTHON_APP = REPO / "backend" / "python" / "app"

# Every middleware that refuses a signed-in member for not being an org admin.
# userAdminOrSelfCheck is left out on purpose: members pass it for their own id.
# platformAdminCheck (config.ts) guards instance-wide figures; a member never passes it.
ADMIN_MIDDLEWARES = frozenset({"userAdminCheck", "platformAdminCheck"})
# A build whose admin check runs under a name of its own lists it in its suite extension's admin_routes.py, with any
# admin route the source reader and the route inventory disagree on (SOURCE_READER_DIFFERS: route -> why).
_EXTENSIONS = suite_extensions.modules("admin_routes")
ADMIN_MIDDLEWARES = frozenset(
    suite_extensions.add_rows(ADMIN_MIDDLEWARES, "ADMIN_MIDDLEWARES", _EXTENSIONS, key=lambda name: name))
SHARED_SOURCE_READER_DIFFERS: dict[tuple[str, str], str] = {
    (method, f"/api/v1/data-explorer{path}"): "the router adds each route through a helper whose path is a variable"
    for method, path in (("GET", "/status"), ("POST", "/session"), ("POST", "/graph/schema"),
                         ("POST", "/graph/search"), ("POST", "/graph/node"), ("POST", "/graph/expand"))
} | {
    (method, f"/api/v1/dashboards{path}"): "the routes of sharing are added to the router by a function in the ee folder"
    for method, path in (("GET", "/admin/shared"), ("POST", "/:dashboardId/admin-unshare"))
}
SOURCE_READER_DIFFERS: dict[tuple[str, str], str] = suite_extensions.add_items(
    SHARED_SOURCE_READER_DIFFERS, "SOURCE_READER_DIFFERS", _EXTENSIONS)  # type: ignore[assignment]

_METHODS = ("get", "post", "put", "patch", "delete")
_ROUTE_CALL = re.compile(r"\brouter\s*\.\s*(get|post|put|patch|delete|use)\s*\(")
_FACTORY = re.compile(r"export\s+(?:function\s+|const\s+)(create\w+Router)\b")
# The prefix is a string literal or the name of a string constant. The router may be
# handed through one wrapper that decides whether it serves (``whenHarnessSwitchedOn``),
# or builds it on first use (``lazy(() => createXRouter(...))``): it is still mounted
# at that prefix.
_MOUNT = re.compile(
    r"\bapp\.use\(\s*(?:'([^']+)'|([A-Z][A-Z0-9_]*))\s*,\s*"
    r"(?:\w+\(\s*(?:\(\s*\)\s*=>\s*)?)?(create\w+Router)\s*\(", re.S)
# A plug-in mounts one router through its context and fills it with a factory of the routes module it imports the
# prefix constant from: every ``create*Router`` of that module is mounted at that prefix.
_PLUGIN_MOUNT = re.compile(r"\bctx\.useRouter\(\s*([A-Z][A-Z0-9_]*)\s*,")
_HANDED = re.compile(r"\b(serve\w+With)\(\s*(create\w+Router)\b")
_IMPORT = re.compile(r"\bimport\s*\{([^}]*)\}\s*from\s*'(\.[^']+)'", re.S)
_PATH_CONST = re.compile(r"\bconst\s+([A-Z][A-Z0-9_]*)\s*=\s*'([^']+)'\s*;")
_CONST_ARRAY = re.compile(r"\bconst\s+(\w+)\s*=\s*\[")
_STRING = re.compile(r"""^\s*(['"`])(.*?)\1\s*$""", re.S)


@dataclass(frozen=True)
class DiscoveredRoute:
    method: str
    path: str
    source: str
    # Middleware that runs before the admin check. A validator here means a
    # member's request must be well formed to reach the check at all.
    before_admin: tuple[str, ...]
    # Middleware between the admin check and the handler. A validator here is
    # what stops an admin's deliberately malformed request before any write.
    after_admin: tuple[str, ...] = ()


def _read(path: Path) -> str:
    # The readers here pass over every source file several times.
    stat = path.stat()
    return _read_cached(path, stat.st_mtime_ns, stat.st_size)


@functools.lru_cache(maxsize=16384)
def _read_cached(path: Path, _mtime_ns: int, _size: int) -> str:
    return path.read_text(encoding="utf-8")


@functools.lru_cache(maxsize=16384)
def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", lambda m: " " * len(m.group(0)), text, flags=re.S)
    return re.sub(r"(?<![:'\"`])//[^\n]*", lambda m: " " * len(m.group(0)), text)


def _call_arguments(text: str, open_paren: int) -> list[str]:
    """Top-level arguments of the call whose ``(`` is at ``open_paren``."""
    depth = 0
    args: list[str] = []
    start = open_paren + 1
    i = open_paren
    quote: str | None = None
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                args.append(text[start:i])
                return [a.strip() for a in args if a.strip()]
        elif ch == "," and depth == 1:
            args.append(text[start:i])
            start = i + 1
        i += 1
    raise ValueError(f"unbalanced call at offset {open_paren}")


def _middleware_name(arg: str) -> str:
    """``userAdminCheck`` for ``userAdminCheck``, ``ValidationMiddleware.validate``
    for ``ValidationMiddleware.validate(schema)``, the whole text otherwise."""
    head = arg.split("(", 1)[0].strip()
    return re.sub(r"\.bind$", "", head)


def _is_admin(arg: str) -> bool:
    return _middleware_name(arg) in ADMIN_MIDDLEWARES


def _sources(node_src: Path) -> list[Path]:
    return [
        path for path in sorted(node_src.rglob("*.ts"))
        if "/tests/" not in str(path) and not path.name.endswith((".test.ts", ".spec.ts"))
    ]


def _single(values: dict[str, set[str]]) -> dict[str, str]:
    return {name: next(iter(found)) for name, found in values.items() if len(found) == 1}


def _import_name(entry: str) -> tuple[str, str]:
    """(local name, imported name) of one ``import { ... }`` entry; a ``type`` import names no value."""
    entry = entry.strip()
    if not entry or entry.startswith("type "):
        return "", ""
    imported, _, local = entry.partition(" as ")
    return (local or imported).strip(), imported.strip()


class _PathConstants:
    """String constants a mount can name as its prefix, read in the scope TypeScript gives them: in a file, its own
    constant, else the one it imports by that name from a relative module, else a name the whole tree gives one
    value. Two modules may give one name different values; each file still reads its own."""

    def __init__(self, sources: list[Path]) -> None:
        self._texts = {path.resolve(): _strip_comments(_read(path)) for path in sources}
        self._found: dict[Path, dict[str, set[str]]] = {}
        values: dict[str, set[str]] = {}
        for path, text in self._texts.items():
            found = self._found.setdefault(path, {})
            for match in _PATH_CONST.finditer(text):
                found.setdefault(match.group(1), set()).add(match.group(2))
                values.setdefault(match.group(1), set()).add(match.group(2))
        self._tree = _single(values)
        self._scopes: dict[Path, dict[str, str]] = {}

    def of(self, path: Path) -> dict[str, str]:
        """Name -> value of every string constant ``path`` can read."""
        path = path.resolve()
        if path not in self._scopes:
            scope = dict(self._tree)
            for names, module in _IMPORT.findall(self._texts.get(path, "")):
                origin = _single(self._found.get((path.parent / f"{module}.ts").resolve(), {}))
                for local, imported in map(_import_name, names.split(",")):
                    if local and imported in origin:
                        scope[local] = origin[imported]
            scope.update(_single(self._found.get(path, {})))
            self._scopes[path] = scope
        return self._scopes[path]


def router_mounts(node_src: Path = NODE_SRC) -> dict[str, set[str]]:
    """Router factory name -> every prefix the app mounts it at.

    Most routers are mounted in ``app.ts``, but a module may mount its own on
    the app it is handed, and a plug-in mounts its own through its context,
    so every source file is read. A prefix may be a string constant; one that
    cannot be resolved is not recorded.
    """
    sources = _sources(node_src)
    constants = _PathConstants(sources)
    mounts: dict[str, set[str]] = {}
    for path in sources:
        text = _read(path)
        if "app.use(" not in text:
            continue
        for match in _MOUNT.finditer(text):
            line = text[text.rfind("\n", 0, match.start()) + 1:match.start()].lstrip()
            # Not _strip_comments: app.ts has a `//` comment holding `/*`, which
            # it reads as a block comment that blanks most mounts. A mount quoted
            # in a doc comment is skipped here instead.
            if line.startswith(("*", "//", "/*")):
                continue
            prefix = match.group(1) or constants.of(path).get(match.group(2))
            if prefix is not None:
                mounts.setdefault(match.group(3), set()).add(prefix)
    for path in sources:
        text = _read(path)
        if "ctx.useRouter(" not in text:
            continue
        imported = {name.strip(): module for names, module in _IMPORT.findall(text) for name in names.split(",")}
        for name in _PLUGIN_MOUNT.findall(_strip_comments(text)):
            routes_module = (path.parent / f"{imported[name]}.ts") if name in imported else None
            prefix = constants.of(path).get(name)
            if prefix is None or routes_module is None or not routes_module.is_file():
                continue
            for factory in _FACTORY.findall(_read(routes_module)):
                mounts.setdefault(factory, set()).add(prefix)
    # A plug-in may hand its own factory to a function of such a routes module (``serve...With(createXRouter``),
    # which builds the router the module's plug-in mounts in place of the module's own (``replaced_router_factories``):
    # the handed factory is mounted where the module's are.
    for factory, own in _handoffs(sources):
        mounts.setdefault(factory, set()).update(mounts.get(own, set()))
    return mounts


def _handoffs(sources: list[Path]) -> list[tuple[str, str]]:
    """(handed factory, routes module factory it replaces) for each ``serve...With(createXRouter`` in the tree."""
    pairs = []
    for path in sources:
        text = _strip_comments(_read(path))
        imported = {name.strip(): module for names, module in _IMPORT.findall(text) for name in names.split(",")}
        for called, factory in _HANDED.findall(text):
            routes_module = (path.parent / f"{imported[called]}.ts") if called in imported else None
            if routes_module is None or not routes_module.is_file():
                continue
            pairs += [(factory, own) for own in _FACTORY.findall(_read(routes_module)) if own != factory]
    return pairs


def replaced_router_factories(node_src: Path = NODE_SRC) -> set[str]:
    """Router factories a handed one replaces: the tree no longer serves their routes."""
    return {own for _factory, own in _handoffs(_sources(node_src))}


def _join(prefix: str, path: str) -> str:
    joined = prefix.rstrip("/") + ("" if path == "/" else "/" + path.lstrip("/"))
    return joined or "/"


def _source(path: Path) -> str:
    return str(path.relative_to(REPO)) if path.is_relative_to(REPO) else str(path)


def _factory_spans(text: str) -> list[tuple[str, int, int]]:
    """Each router factory in *text*, from where it starts to where the next one does."""
    starts = [(m.group(1), m.start()) for m in _FACTORY.finditer(text)]
    ends = [start for _, start in starts[1:]] + [len(text)]
    return [(name, start, end) for (name, start), end in zip(starts, ends)]


def admin_routes_in_file(
    path: Path, prefix: str, span: tuple[int, int] | None = None,
) -> list[DiscoveredRoute]:
    """The admin routes in *path* (only those between *span*'s offsets, when
    given), joined to *prefix*."""
    text = _strip_comments(_read(path))
    start, end = span if span is not None else (0, len(text))
    # Middleware lists spread into a route (``...guard``), by the const name.
    lists = {m.group(1): _call_arguments(text, m.end() - 1) for m in _CONST_ARRAY.finditer(text)}

    def spread(args: list[str]) -> list[str]:
        out: list[str] = []
        for arg in args:
            name = arg[3:].strip() if arg.startswith("...") else None
            out.extend(lists[name] if name in lists else [arg])
        return out

    found: list[DiscoveredRoute] = []
    # Express applies router.use() middleware to the routes registered after it.
    admin_from_here = False
    used_before: list[str] = []
    for match in _ROUTE_CALL.finditer(text, start, end):
        method = match.group(1)
        args = spread(_call_arguments(text, match.end() - 1))
        if method == "use":
            if args and _STRING.match(args[0]):
                continue  # a sub-path mount, not a middleware for every route
            use_admin_at = next((i for i, a in enumerate(args) if _is_admin(a)), None)
            if not admin_from_here:
                ahead = args if use_admin_at is None else args[:use_admin_at]
                used_before.extend(n for n in map(_middleware_name, ahead) if n)
            if use_admin_at is not None:
                admin_from_here = True
            continue
        if not args:
            continue
        literal = _STRING.match(args[0])
        if not literal:
            continue
        chain = args[1:]
        admin_at = next((i for i, a in enumerate(chain) if _is_admin(a)), None)
        if admin_at is None and not admin_from_here:
            continue
        before = tuple(used_before) + tuple(
            _middleware_name(a) for a in (chain[:admin_at] if admin_at is not None else ())
        )
        # The last argument is the handler itself.
        after = chain[(admin_at + 1 if admin_at is not None else 0):-1]
        found.append(DiscoveredRoute(
            method=method.upper(),
            path=_join(prefix, literal.group(2)),
            source=_source(path),
            before_admin=before,
            after_admin=tuple(_middleware_name(a) for a in after),
        ))
    return found


def discover_admin_routes_in_source(node_src: Path = NODE_SRC) -> list[DiscoveredRoute]:
    """Every admin-gated route the Node API serves, with its full path, read from the source. Kept only as a
    cross-check of the route inventory (``discover_admin_routes``) until it is deleted (issue #8323)."""
    mounts = router_mounts(node_src)
    replaced = replaced_router_factories(node_src)
    routes: list[DiscoveredRoute] = []
    unmounted: list[str] = []
    for path in _sources(node_src):
        text = _read(path)
        if not any(name in text for name in ADMIN_MIDDLEWARES):
            continue
        # Each router has its own prefix, so a file holding several is read router by router.
        for factory, start, end in _factory_spans(_strip_comments(text)):
            if factory in replaced:
                continue
            found = admin_routes_in_file(path, "", (start, end))
            if not found:
                continue
            prefixes = mounts.get(factory, set())
            if len(prefixes) != 1:
                unmounted.append(f"{_source(path)} ({factory})")
                continue
            prefix = next(iter(prefixes))
            routes.extend(replace(route, path=_join(prefix, route.path)) for route in found)
    if unmounted:
        raise AssertionError(
            "Admin routers whose mount prefix could not be read from the source "
            "(mounted with no literal or resolvable constant, or at more than one prefix): "
            + ", ".join(unmounted)
        )
    return routes


# Any route a router registers, every method included (``all``). ``receiver.router`` is not one: that is the Slack
# bot's own server, which listens on its own port.
_ANY_ROUTE_CALL = re.compile(r"(?<![\w.])router\s*\.\s*(get|post|put|patch|delete|all)\s*\(")
_APP_MOUNT_CALL = re.compile(r"\bapp\.use\(")
_PLUGIN_MOUNT_CALL = re.compile(r"\bctx\.useRouter\(")
_FACTORY_NAME = re.compile(r"\b(create\w+Router)\b")
_FACTORY_CALL = re.compile(r"\b(create\w+Router)\s*\(")
# Every router factory, exported or not: a module may build its router in a private one its exported ones return.
_ANY_FACTORY = re.compile(r"\b(?:function|const)\s+(create\w+Router)\b")
# A named function: ``function name(``, ``const name = (...) =>``, or a member ``name: (...) =>`` of an object.
_CALLABLE = re.compile(
    r"\bfunction\s+(\w+)\s*[<(]|\b(?:const|let)\s+(\w+)\s*=\s*(?:async\s*)?\(|(?:^|(?<=[{,;]))\s*(\w+)\s*:\s*(?:async\s*)?\(",
    re.M)
_IMPORT_EXPORT_LIST = re.compile(r"\b(?:import|export)\s+(?:type\s+)?\{[^}]*\}")
# Route forms this reader does not pin down. Each reads as served (``routes_serving``: never as gone).
_VERBS = "get|post|put|patch|delete|all"
_ROUTER_BINDING = re.compile(r"\b(\w+)\s*(?::\s*[\w.<>]+\s*)?=\s*(?:express\s*\.\s*)?Router\s*\(")
_THIS_ROUTE_CALL = re.compile(rf"\bthis\s*\.\s*(\w+)\s*\.\s*({_VERBS})\s*\(")
_APP_ROUTE_CALL = re.compile(rf"\bapp\s*\.\s*({_VERBS})\s*\(")
_NEW_ROUTER = re.compile(r"(?:express\s*\.\s*)?Router\s*\(\s*\)")
_PLUGIN_ROUTER = re.compile(r"\bctx\.useRouter\(\s*([A-Z][A-Z0-9_]*)\s*,\s*(\w+)\s*\)")
_TERNARY = re.compile(r"""^.*?\?\s*(['"`][^'"`]*['"`])\s*:\s*(['"`][^'"`]*['"`])\s*$""", re.DOTALL)


def _in_comment(text: str, offset: int) -> bool:
    line = text[text.rfind("\n", 0, offset) + 1:offset].lstrip()
    return line.startswith(("*", "//", "/*"))


def _destructured(text: str, start: int, end: int) -> str | None:
    """For a name at ``text[start:end]``: "alias" when it is a key renamed in a destructuring (``const { name: x } =``),
    "plain" when it is bound under its own name there (``const { name } =``), None when it is not in a destructuring."""
    open_brace, close_brace = text.rfind("{", 0, start), text.find("}", end)
    if open_brace < 0 or close_brace < 0 or "}" in text[open_brace:start] or "{" in text[end:close_brace]:
        return None
    if not re.search(r"\b(?:const|let|var)\s*$", text[:open_brace]) or not re.match(r"\s*=", text[close_brace + 1:]):
        return None
    return "alias" if re.match(r"\s*:\s*\w", text[end:]) else "plain"


_RESPONDS = re.compile(r"\.\s*(?:send|sendStatus|sendFile|json|jsonp|end|redirect|render|download|write|pipe)\s*\(")


def _passes_on(text: str, handler: str) -> bool:
    """Whether a ``use`` handler is middleware that hands every request on: a function, inline or defined in ``text``,
    that calls ``next(`` and answers nothing itself. Anything else (a name defined elsewhere, a proxy) may answer."""
    body = handler
    if re.fullmatch(r"\w+", handler):
        definition = re.search(
            rf"\bfunction\s+{re.escape(handler)}\s*\(|\b(?:const|let)\s+{re.escape(handler)}\s*(?::[^=]+)?=\s*(?:async\s*)?\(",
            text,
        )
        span = _body_span(text, definition.start(), len(text)) if definition else None
        if span is None:
            return False
        body = text[span[0]:span[1]]
    return bool(re.search(r"\bnext\s*\(", body)) and not _RESPONDS.search(body)


def _brace_depths(text: str) -> list[int]:
    """The ``{}`` depth at each offset of *text*, strings and template text skipped."""
    depths = [-1] * (len(text) + 1)
    depth, i, quote = 0, 0, None
    modes: list[int] = []  # depth at each open ``${`` of a template string
    in_template = False
    while i < len(text):
        ch = text[i]
        depths[i] = depth
        if in_template:
            if ch == "\\":
                i += 1
            elif ch == "`":
                in_template = False
            elif ch == "$" and text[i + 1:i + 2] == "{":
                modes.append(depth)
                depth += 1
                in_template = False
                i += 1
        elif quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "`":
            in_template = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if modes and depth == modes[-1]:
                modes.pop()
                in_template = True
        i += 1
    depths[len(text)] = depth
    # An escaped character or the ``{`` of a ``${`` was stepped over: it holds the depth before it.
    for i in range(1, len(text)):
        if depths[i] == -1:
            depths[i] = depths[i - 1]
    return depths


def _local_paths(text: str, name: str, at: int, constants: dict[str, str], depths: list[int]) -> list[str] | None:
    """What a ``const`` name used at offset ``at`` holds: the nearest binding before it that is still in scope there
    (the brace depth never drops below the binding's in between). None when there is none or it cannot be read."""
    binds = re.compile(rf"\bconst\s+{re.escape(name)}\s*(?::[^=;]+)?=\s*([^;]+);")
    for binding in reversed(list(binds.finditer(text, 0, at))):
        if min(depths[binding.start():at + 1]) >= depths[binding.start()]:
            return _paths_of(binding.group(1).strip(), constants)
    return None


_TEMPLATE_NAME = re.compile(r"\$\{\s*(\w+)\s*\}")


def _expand(path: str, text: str, at: int, constants: dict[str, str], depths: list[int], depth: int = 0) -> list[str]:
    """``path`` with each ``${name}`` a local ``const`` in scope at ``at`` holds put in, every choice of each. A part
    that cannot be read is left, so it still matches any segments."""
    match = _TEMPLATE_NAME.search(path)
    if match is None or depth > 4:
        return [path]
    held = _local_paths(text, match.group(1), at, constants, depths)
    if held is None:
        head, tail = path[:match.end()], path[match.end():]
        return [head + rest for rest in _expand(tail, text, at, constants, depths, depth)]
    return [
        expanded
        for value in held
        for expanded in _expand(path[:match.start()] + value + path[match.end():], text, at, constants, depths, depth + 1)
    ]


def _paths_of(expr: str, constants: dict[str, str]) -> list[str] | None:
    """Every path an expression can be: a string, a string constant, or ``cond ? 'a' : 'b'``. None when it cannot be
    read."""
    literal = _STRING.match(expr)
    if literal:
        return [literal.group(2)]
    if expr in constants:
        return [constants[expr]]
    choice = _TERNARY.match(expr)
    if choice:
        return [_STRING.match(side).group(2) for side in choice.groups()]
    return None


def _mount_prefixes(arg: str, constants: dict[str, str]) -> list[str] | None:
    """The prefixes an ``app.use`` first argument names: a string, a string constant, or an array of those."""
    if arg.startswith("[") and arg.endswith("]"):
        found: list[str] = []
        for item in _call_arguments(arg, 0):
            paths = _paths_of(item, constants)
            if paths is None:
                return None
            found += paths
        return found or None
    paths = _paths_of(arg, constants)
    return paths if paths is not None and all(paths) and not any("${" in p for p in paths) else None


def _app_mounts(sources: list[Path], constants: _PathConstants) -> tuple[dict[str, set[str]], set[str]]:
    """Every ``app.use`` that mounts a router factory: (factory -> read prefixes, factories mounted somewhere unread).

    The router may come after other middleware (``app.use('/docs', csp, createDocsRouter())``), and may be a local
    name bound to a factory's router (``const r = createXRouter(); app.use(['/a', '/b'], r)``).
    """
    mounts: dict[str, set[str]] = {}
    unread: set[str] = set()
    for path in sources:
        text = _read(path)
        if "app.use(" not in text:
            continue
        bound = dict(re.findall(r"\bconst\s+(\w+)\s*=\s*(?:\w+\(\s*)?(create\w+Router)\s*\(", text))
        for match in _APP_MOUNT_CALL.finditer(text):
            if _in_comment(text, match.start()):
                continue
            args = _call_arguments(text, match.end() - 1)
            if not args:
                continue
            routers = set(_FACTORY_NAME.findall(",".join(args[1:])))
            routers |= {bound[arg] for arg in args[1:] if arg in bound}
            prefixes = _mount_prefixes(args[0], constants.of(path))
            if prefixes is None:
                # A mount with no prefix argument, or one that cannot be read.
                routers |= set(_FACTORY_NAME.findall(args[0]))
                unread |= routers
                continue
            for factory in routers:
                mounts.setdefault(factory, set()).update(prefixes)
    return mounts, unread


def _unread_mounts(sources: list[Path], constants: _PathConstants) -> set[str]:
    """Router factories mounted at least once at a prefix that cannot be read: an ``app.use`` whose prefix is not a
    string, a string constant or an array of those names them, or a plug-in mounts their module at a constant this
    tree gives no one value."""
    unread = set(_app_mounts(sources, constants)[1])
    for path in sources:
        text = _read(path)
        if "ctx.useRouter(" not in text:
            continue
        imported = {name.strip(): module for names, module in _IMPORT.findall(text) for name in names.split(",")}
        for match in _PLUGIN_MOUNT_CALL.finditer(text):
            if _in_comment(text, match.start()):
                continue
            args = _call_arguments(text, match.end() - 1)
            if args and args[0] in constants.of(path):
                continue
            unread.update(_FACTORY_NAME.findall(",".join(args)))
            module = imported.get(args[0]) if args else None
            routes_module = (path.parent / f"{module}.ts") if module else None
            if routes_module is not None and routes_module.is_file():
                unread.update(_FACTORY.findall(_read(routes_module)))
    for factory, own in _handoffs(sources):
        if own in unread:
            unread.add(factory)
    return unread


def _plugin_helper_mounts(sources: list[Path], constants: _PathConstants) -> dict[Path, str]:
    """Routes module -> the prefix its plug-in mounts it at, for a module whose routes a helper adds outside any
    factory (``addXRoute(router)``) and whose helpers only that plug-in's own files call."""
    pinned: dict[Path, str] = {}
    texts = {path: _strip_comments(_read(path)) for path in sources}
    for path, text in texts.items():
        imported = {name.strip(): module for names, module in _IMPORT.findall(text) for name in names.split(",")}
        for name in _PLUGIN_MOUNT.findall(text):
            routes_module = (path.parent / f"{imported[name]}.ts") if name in imported else None
            prefix = constants.of(path).get(name)
            if prefix is None or routes_module is None or routes_module not in texts:
                continue
            module_text = texts[routes_module]
            spans = _all_factory_spans(module_text)
            head = module_text[:spans[0][1]] if spans else module_text
            helpers = re.findall(r"\bexport\s+(?:async\s+)?function\s+(\w+)", head)
            called_elsewhere = any(
                re.search(rf"\b{re.escape(helper)}\s*\(", other)
                for other_path, other in texts.items()
                if other_path.parent != path.parent
                for helper in helpers
            )
            if helpers and not called_elsewhere:
                pinned[routes_module] = prefix
    return pinned


def _all_factory_spans(text: str) -> list[tuple[str, int, int]]:
    """Each router factory in *text*, exported or not, from where it starts to where the next one does."""
    starts = [(m.group(1), m.start()) for m in _ANY_FACTORY.finditer(text)]
    ends = [start for _, start in starts[1:]] + [len(text)]
    return [(name, start, end) for (name, start), end in zip(starts, ends)]


_TEMPLATE_PART = re.compile(r"\$\{[^}]*\}")
_ANY = ("any",)  # any number of segments
_ONE = ("one",)  # exactly one segment


def _tokens(path: str | None) -> tuple[tuple[str, ...], ...]:
    """An Express path as segments: a literal, a parameter (one segment of any value), or a part that may span any
    number of them (``*``, a regex group, an optional part, a ``${...}`` of a template string). A path that cannot be
    read at all is one such part."""
    if path is None:
        return (_ANY,)
    tokens = []
    # Groups first: one may hold a "/" (``(a|b/c)``), so splitting before would leave half of it as a literal.
    for segment in _groups_marked(_TEMPLATE_PART.sub("\0", path)).split("/"):
        if not segment:
            continue
        if any(mark in segment for mark in ("\0", "*", "(", ")", "?", "+")):
            tokens.append(_ANY)
        elif segment.startswith((":", "{")) or ":" in segment:
            # A parameter, at the start or after a literal (``push:kind``): either way one segment of some value.
            tokens.append(_ONE)
        else:
            # Express matches paths and mount prefixes ignoring case (no router here sets caseSensitive).
            tokens.append(("lit", segment.lower()))
    return tuple(tokens)


def _groups_marked(path: str) -> str:
    """``path`` with every regex group, nested ones included and any ``?``, ``*`` or ``+`` after it, replaced by a NUL
    character, which ``_tokens`` reads as a part that may span segments. An unbalanced group runs to the end of the path."""
    out, depth = [], 0
    i = 0
    while i < len(path):
        ch = path[i]
        if ch == "\\" and i + 1 < len(path):
            if depth == 0:
                out.append(path[i:i + 2])
            i += 2
            continue
        if ch == "(":
            if depth == 0:
                out.append("\0")
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
            if depth == 0:
                while i + 1 < len(path) and path[i + 1] in "?*+":
                    i += 1
        elif depth == 0:
            out.append(ch)
        i += 1
    return "".join(out)


@functools.lru_cache(maxsize=4096)
def _overlap(a: tuple[tuple[str, ...], ...], b: tuple[tuple[str, ...], ...]) -> bool:
    """Whether some path matches both segment patterns."""
    if a and a[0] == _ANY:
        return _overlap(a[1:], b) or (bool(b) and _overlap(a, b[1:]))
    if b and b[0] == _ANY:
        return _overlap(a, b[1:]) or (bool(a) and _overlap(a[1:], b))
    if not a or not b:
        return not a and not b
    return (a[0] == b[0] or _ONE in (a[0], b[0])) and _overlap(a[1:], b[1:])


def _body_span(text: str, start: int, end: int) -> tuple[int, int] | None:
    """Where the braced body of the factory defined at ``start`` runs, or None when it has no braced body."""
    open_paren = text.find("(", start, end)
    if open_paren < 0:
        return None
    depth, i, quote = 0, open_paren, None
    while i < end:  # the closing ``)`` of the parameters
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            quote = None if ch == quote else quote
        elif ch in "'\"`":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                break
        i += 1
    # The body is the first ``{`` after the parameters, unless an arrow returns an expression first (``=> createX(...)``).
    arrow_or_type = re.match(r"[^{;]*?(\{)", text[i:end], re.DOTALL)
    if not arrow_or_type or re.search(r"=>\s*[^{\s]", arrow_or_type.group(0)):
        return None
    body_open = i + arrow_or_type.start(1)
    depth, j, quote = 0, body_open, None
    while j < len(text):
        ch = text[j]
        if quote:
            if ch == "\\":
                j += 2
                continue
            quote = None if ch == quote else quote
        elif ch in "'\"`":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return body_open, j + 1
        j += 1
    return None


@functools.lru_cache(maxsize=8)
def _route_index(node_src: Path) -> tuple[tuple[str, str | None, frozenset[str] | None, str], ...]:
    """(method, own path or None if unread, the read prefixes it is pinned to or None, source) of every route."""
    sources = _sources(node_src)
    constants = _PathConstants(sources)
    mounts = {factory: set(prefixes) for factory, prefixes in router_mounts(node_src).items()}
    for factory, prefixes in _app_mounts(sources, constants)[0].items():
        mounts.setdefault(factory, set()).update(prefixes)
    unread = _unread_mounts(sources, constants)
    replaced = replaced_router_factories(node_src)
    helper_pins = _plugin_helper_mounts(sources, constants)
    texts = {source: _strip_comments(_read(source)) for source in sources}
    # A router mounted on another router's sub-path (``router.use('/links', createLinkRouter(...))``) is served at
    # every prefix of that router joined to the sub-path; one a factory returns (``return createXRouter(...)``) at
    # every prefix of that factory.
    nested: dict[str, set[tuple[str, str]]] = {}
    for source, text in texts.items():
        for factory, start, end in _all_factory_spans(text):
            used: set[int] = set()
            for match in _ROUTE_CALL.finditer(text, start, end):
                if match.group(1) != "use":
                    continue
                args = _call_arguments(text, match.end() - 1)
                children = _FACTORY_NAME.findall(",".join(args[1:]))
                used.update(m.start() for m in _FACTORY_CALL.finditer(text, match.end(), end) if m.group(1) in children)
                literal = _STRING.match(args[0]) if args else None
                sub = literal.group(2) if literal else constants.of(source).get(args[0]) if args else None
                if sub is not None and "${" in sub:
                    sub = None
                for child in children:
                    if sub is None:
                        unread.add(child)
                    else:
                        nested.setdefault(child, set()).add((factory, sub))
            body = _body_span(text, start, end)
            if body is None:
                # An arrow that returns another factory's router (``(...): Router => createXRouter(...)``).
                returned = re.match(r"[^;{]*?=>\s*(create\w+Router)\s*\(", text[start:end], re.DOTALL)
                if returned and returned.group(1) != factory:
                    nested.setdefault(returned.group(1), set()).add((factory, "/"))
                continue
            for call in _FACTORY_CALL.finditer(text, *body):
                child = call.group(1)
                if child == factory or call.start() in used:
                    continue
                if re.search(r"\breturn\s+$", text[body[0]:call.start()]):
                    nested.setdefault(child, set()).add((factory, "/"))
                else:
                    # Built inside another router in a way not read here: it may be served under that router.
                    unread.add(child)
    pinned_at: dict[str, frozenset[str] | None] = {}

    def prefixes(factory: str, seen: frozenset[str] = frozenset()) -> frozenset[str] | None:
        """Every prefix ``factory`` is served at, or None when any of them cannot be read."""
        if factory in pinned_at:
            return pinned_at[factory]
        if factory in unread or factory in seen:
            return None
        found = set(mounts.get(factory, ()))
        for parent, sub in nested.get(factory, ()):
            above = prefixes(parent, seen | {factory})
            if above is None:
                found = set()
                break
            found |= {_join(prefix, sub) for prefix in above}
        pinned_at[factory] = frozenset(found) or None
        return pinned_at[factory]

    # Every named function body: factories, ``function name(`` and ``name: (...) => {`` / ``name = (...) => {``.
    factory_bodies = {
        source: [(factory, *body) for factory, start, end in _all_factory_spans(text) if (body := _body_span(text, start, end))]
        for source, text in texts.items()
    }
    read_callables: dict[Path, tuple[list[tuple[str, int, int]], set[int]]] = {}

    def callables(source: Path) -> tuple[list[tuple[str, int, int]], set[int]]:
        """(name, body start, body end) of each named function in ``source`` but its factories, and where each name
        is defined. Read only for the files a helper or its callers are in."""
        if source not in read_callables:
            text, found, defined = texts[source], [], set()
            for match in _CALLABLE.finditer(text):
                name = match.group(match.lastindex)
                if _FACTORY_NAME.fullmatch(name) or (body := _body_span(text, match.start(), len(text))) is None:
                    continue
                found.append((name, *body))
                defined.add(match.start(match.lastindex))
            read_callables[source] = found, defined
        return read_callables[source]

    helper_pinned: dict[str, frozenset[str] | None] = {}

    def enclosing(source: Path, at: int) -> tuple[str, bool] | None:
        """The innermost named function whose body holds offset ``at``, and whether it is a router factory."""
        held = [(end - start, name, True) for name, start, end in factory_bodies[source] if start <= at < end]
        held += [(end - start, name, False) for name, start, end in callables(source)[0] if start <= at < end]
        return min(held)[1:] if held else None

    read_depths: dict[Path, list[int]] = {}

    def depths_of(source: Path) -> list[int]:
        if source not in read_depths:
            read_depths[source] = _brace_depths(texts[source])
        return read_depths[source]

    def plugin_router_prefixes(source: Path, args: list[str], at: int) -> frozenset[str] | None:
        """The prefix of a router a plug-in built here and mounted at a constant (``const r = Router();
        ctx.useRouter(MOUNT_PATH, r)``), when one of ``args`` names it in scope at ``at``. None otherwise."""
        text = texts[source]
        if "ctx.useRouter(" not in text:
            return None
        depths = depths_of(source)
        for arg in args:
            for mount in reversed(list(_PLUGIN_ROUTER.finditer(text, 0, at))):
                if mount.group(2) != arg or mount.group(1) not in constants.of(source):
                    continue
                binding = re.compile(rf"\b(?:const|let)\s+{re.escape(arg)}\s*(?::[^=;]+)?=\s*(?:express\s*\.\s*)?Router\s*\(")
                bound = [b for b in binding.finditer(text, 0, mount.start())]
                if bound and min(depths[bound[-1].start():at + 1]) >= depths[bound[-1].start()]:
                    return frozenset({constants.of(source)[mount.group(1)]})
        return None

    def pinned_at_callers(helper: str, seen: frozenset[str] = frozenset()) -> frozenset[str] | None:
        """Every prefix of a router a helper is handed, when each place that names it is a call handing it ``router``
        from a factory (that factory's prefixes) or from a helper pinned the same way. None when any other place names
        it: a value handed on, a call from elsewhere or with another router may reach a router mounted anywhere."""
        if helper in helper_pinned:
            return helper_pinned[helper]
        if helper in seen:
            return None
        found: set[str] = set()
        named = re.compile(rf"(?<![\w$]){re.escape(helper)}\b")
        aliased = re.compile(rf"(?<![\w$]){re.escape(helper)}\s+as\s+\w")
        for source, text in texts.items():
            if helper not in text:
                continue
            # Called under another name (``import { helper as x }``, ``export { helper as x }``, a default export), the
            # helper's calls are not all read here: it may be handed a router mounted anywhere.
            lists = _IMPORT_EXPORT_LIST.findall(text)
            if any(aliased.search(listed) for listed in lists) or re.search(
                rf"\bexport\s+default\s+(?:async\s+)?(?:function\s+)?{re.escape(helper)}\b", text,
            ):
                helper_pinned[helper] = None
                return None
            # Names in ``import { ... }`` and ``export { ... }`` lists are not uses; blanked to the same length.
            unlisted = _IMPORT_EXPORT_LIST.sub(lambda m: " " * len(m.group(0)), text)
            for match in named.finditer(unlisted):
                if match.start() in callables(source)[1]:
                    continue
                after = text[match.end():match.end() + 200].lstrip()
                destructured = _destructured(text, match.start(), match.end())
                if destructured == "alias":
                    helper_pinned[helper] = None  # ``const { helper: x } = ...``: called as x, which is not read
                    return None
                if destructured == "plain":
                    continue  # ``const { helper } = await import(...)``: binds the same name, whose calls are read
                if after.startswith(":") and re.search(r"(?:^|[{,;])\s*$", text[:match.start()][-200:]):
                    continue  # a member's key, in its definition or its type: not a use
                if not after.startswith("("):
                    helper_pinned[helper] = None
                    return None
                args = _call_arguments(text, text.index("(", match.end()))
                if args and all(re.match(r"\w+\??\s*:", arg) for arg in args):
                    continue  # a typed signature (an interface member), not a call
                caller = enclosing(source, match.start())
                above = plugin_router_prefixes(source, args, match.start())
                if above is None and "router" in args and caller is not None:
                    above = prefixes(caller[0]) if caller[1] else pinned_at_callers(caller[0], seen | {helper})
                if above is None and caller is not None and caller[1] and any(_NEW_ROUTER.fullmatch(arg) for arg in args) \
                        and re.search(r"\breturn\s+$", text[:match.start()]):
                    above = prefixes(caller[0])  # ``return helper(Router(), ...)`` in a factory: that factory's router
                if above is None:
                    helper_pinned[helper] = None
                    return None
                found |= above
        helper_pinned[helper] = frozenset(found) or None
        return helper_pinned[helper]

    index = []
    for source, text in texts.items():
        here = constants.of(source)
        depths = depths_of(source) if ("router" in text or "app." in text) else []
        helper_pin = frozenset({helper_pins[source]}) if source in helper_pins else None
        # A route is pinned to the factory whose braced body holds it. One outside every body, before, between or after the
        # factories, belongs to none: it is a helper's, pinned where every caller of that helper is read.
        bodies = factory_bodies[source]

        def pin_of(at: int) -> tuple[bool, frozenset[str] | None]:
            """(whether a handed factory replaced the router there, the prefixes the router ``router`` at ``at`` has)."""
            factory = next((name for name, start, end in reversed(bodies) if start <= at < end), None)
            if factory in replaced:
                return True, None
            if factory:
                return False, prefixes(factory)
            helper = enclosing(source, at)
            return False, (pinned_at_callers(helper[0]) if helper else None) or helper_pin

        def own_paths(args: list[str], at: int) -> list[str | None]:
            owns = _paths_of(args[0], here) if args else None
            if owns is None and args and args[0].startswith("["):
                owns = _mount_prefixes(args[0], here)  # ``app.get(['/a', '/a/'], ...)``
            if owns is None and args and re.fullmatch(r"\w+", args[0]):
                owns = _local_paths(text, args[0], at, here, depths)
            if owns is not None:
                owns = [whole for own in owns for whole in _expand(own, text, at, here, depths)]
            return list(owns) if owns is not None else [None]

        def add(verb: str, owns: list[str | None], pinned: frozenset[str] | None) -> None:
            index.extend((verb, own, pinned, _source(source)) for own in owns)

        for match in _ANY_ROUTE_CALL.finditer(text):
            gone, pinned = pin_of(match.start())
            if not gone:
                add(match.group(1), own_paths(_call_arguments(text, match.end() - 1), match.start()), pinned)

        # The forms below are not pinned to a mount here; each route reads as served under any prefix it could have.
        others = {m.group(1) for m in _ROUTER_BINDING.finditer(text)} - {"router"}
        receivers = "|".join(["router", *sorted(map(re.escape, others))])
        if others:  # a router held in another name (``const api = Router(); api.patch(...)``)
            for match in re.finditer(rf"(?<![\w.])(?:{'|'.join(sorted(map(re.escape, others)))})\s*\.\s*({_VERBS})\s*\(", text):
                add(match.group(1), own_paths(_call_arguments(text, match.end() - 1), match.start()), None)
        for match in _THIS_ROUTE_CALL.finditer(text):  # a router held on ``this`` (``this.router.patch(...)``)
            if match.group(1) == "router" or match.group(1) in others:
                add(match.group(2), own_paths(_call_arguments(text, match.end() - 1), match.start()), None)
        # A method chosen at run time (``router[spec.method](...)``, ``router['patch'](...)``): any method, any path.
        for match in re.finditer(rf"(?<![\w.])({receivers})\s*\[[^\]]+\]\s*\(", text):
            gone, pinned = pin_of(match.start()) if match.group(1) == "router" else (False, None)
            if not gone:
                add("all", [None], pinned)
        # ``router.route(path).patch(...)``: any method at that path.
        for match in re.finditer(rf"(?<![\w.])({receivers})\s*\.\s*route\s*\(", text):
            gone, pinned = pin_of(match.start()) if match.group(1) == "router" else (False, None)
            if not gone:
                add("all", own_paths(_call_arguments(text, match.end() - 1), match.start()), pinned)
        # ``router.use(path, handler)`` with no router factory among the handlers: a handler that may answer every method
        # under that path (a proxy). A nested factory is read above, with its own routes.
        for match in re.finditer(rf"(?<![\w.])({receivers})\s*\.\s*use\s*\(", text):
            args = _call_arguments(text, match.end() - 1)
            if len(args) < 2 or _FACTORY_NAME.search(",".join(args[1:])):
                continue
            subs = _paths_of(args[0], here)
            if subs is None:
                continue  # no path: middleware for the whole router, or a router held in a name (read above)
            if all(_passes_on(text, handler) for handler in args[1:]):
                continue  # middleware that always hands on to the routes after it (``noStore``)
            gone, pinned = pin_of(match.start()) if match.group(1) == "router" else (False, None)
            if not gone:
                add("all", [_join(sub, "*") for sub in subs], pinned)
        # ``app.patch(path, ...)``: a route of the app itself, at its own path.
        for match in _APP_ROUTE_CALL.finditer(text):
            add(match.group(1), own_paths(_call_arguments(text, match.end() - 1), match.start()), frozenset({"/"}))
    return tuple(index)


def _answering_methods(method: str) -> frozenset[str]:
    """The route methods, lower case, that answer a request: its own, ``all``, and for HEAD also GET (Express serves a
    HEAD request with a GET route when no HEAD route matches)."""
    method = method.lower()
    return frozenset({method, "all", *(("get",) if method == "head" else ())})


def routes_serving_in_source(method: str, path: str, node_src: Path = NODE_SRC) -> list[str]:
    """The source files with a route, admin-gated or not, that may answer ``method path``.

    A route of a router mounted only at prefixes that were read matches when one of them joined to its path is
    ``path``. Mounts are read through middleware ahead of the router, arrays of prefixes, routers held in a name, routers
    nested on a sub-path or returned by an exported factory, and a plug-in's route helpers. A helper that adds routes
    to a router it is handed is pinned to the prefixes of every router handed to it, when each place that names it is a
    call handing it ``router`` from a factory or from another helper pinned this way (``pinned_at_callers``). A route's own path is read
    from a string, a string constant, a ``cond ? 'a' : 'b'`` choice, or a local ``const`` in scope where it is used,
    ``${...}`` parts included. Any other route (its router has an unread mount or none, or it is built inside another
    router in a way not read here) matches when it could be ``path`` under some prefix, and a path that cannot be read
    matches any. Paths are compared as patterns (``_tokens``): they match when some path fits both, so a parameter on
    either side matches any one segment. What the reader cannot pin down reads as served, never as gone. The Slack
    bot's ``receiver.router`` is its own server, not this app.

    Kept only as a cross-check of ``routes_serving``, which reads the route inventory, until it is deleted (issue
    #8323): a few routers have a root, template or unreadable path behind a mount it does not follow, so it cannot
    prove most GET, POST, PUT and DELETE routes unserved.
    """
    listed = _tokens(path)
    found: set[str] = set()
    for verb, own, pinned, source in _route_index(node_src):
        if verb not in _answering_methods(method):
            continue
        heads = [_tokens(prefix) for prefix in pinned] if pinned is not None else [(_ANY,)]
        if any(_overlap(head + _tokens(own), listed) for head in heads):
            found.add(source)
    return sorted(found)


# The routes the Node API serves, generated from its routers by backend/nodejs/apps/scripts/route-inventory and kept
# current by its --check in CI. A build with more routes puts its own next to its suite extensions.
NODE_ROUTES = Path(__file__).resolve().parent / "node_routes.json"


def node_routes(path: Path | None = None) -> list[dict]:
    """Each route of the inventory: ``{"method", "path", "middleware"}``, the middleware in the order it runs."""
    if path is None:
        found = [d / "node_routes.json" for d in suite_extensions.extension_dirs() if (d / "node_routes.json").is_file()]
        if len(found) > 1:
            raise ValueError(f"more than one route inventory: {found}")
        path = found[0] if found else NODE_ROUTES
    return json.loads(path.read_text(encoding="utf-8"))["routes"]


def discover_admin_routes(inventory: list[dict] | None = None) -> list[DiscoveredRoute]:
    """Every admin-gated route of the route inventory, with the middleware before and after its admin check. A route
    registered more than once with different middleware gives one entry per chain."""
    found: dict[tuple[str, str, tuple[str, ...], tuple[str, ...]], DiscoveredRoute] = {}
    for route in node_routes() if inventory is None else inventory:
        chain = route["middleware"]
        at = next((i for i, name in enumerate(chain) if name in ADMIN_MIDDLEWARES), None)
        if at is None:
            continue
        found[(route["method"], route["path"], tuple(chain[:at]), tuple(chain[at + 1:]))] = DiscoveredRoute(
            method=route["method"],
            path=route["path"],
            source="node_routes.json",
            before_admin=tuple(chain[:at]),
            after_admin=tuple(chain[at + 1:]),
        )
    return list(found.values())


def validated_after_admin(method: str, path: str, inventory: list[dict] | None = None) -> bool:
    """Whether every chain the inventory lists for exactly ``method path`` runs ``validateRequest`` after its admin check, or
    anywhere in a chain with no admin check. Every chain counts, the ones without an admin check too: Express hands a
    request to whichever registration answers it, so an admin's malformed request may reach any of them. False when
    the inventory lists none."""
    chains = [
        route["middleware"] for route in (node_routes() if inventory is None else inventory)
        if route["method"] == method and route["path"] == path
    ]

    def validated(chain: list[str]) -> bool:
        at = next((i for i, name in enumerate(chain) if name in ADMIN_MIDDLEWARES), -1)
        return "validateRequest" in chain[at + 1:]

    return bool(chains) and all(validated(chain) for chain in chains)


def reader_differences(
    inventory: list[DiscoveredRoute], source: list[DiscoveredRoute], unserved: set[tuple[str, str]],
    differs: dict[tuple[str, str], str] | None = None,
) -> list[str]:
    """Where the source reader and the inventory disagree on admin routes, beyond the listed differences (``differs``,
    by default ``SOURCE_READER_DIFFERS``) and the ``NOT_SERVED`` keys (``unserved``): a route only one finds, a
    validator after the admin check one reads and the other does not (on every chain of a route), and a listed
    difference that is gone. A listed difference whose route is ``NOT_SERVED`` is not one that is gone: a build that
    no longer serves it cannot take the shared entry out (``suite_extensions.add_items`` only adds)."""
    differs = SOURCE_READER_DIFFERS if differs is None else differs
    by_reader = []
    for routes, validator in ((inventory, "validateRequest"), (source, "ValidationMiddleware.validate")):
        flags: dict[tuple[str, str], set[bool]] = {}
        for route in routes:
            flags.setdefault((route.method, route.path), set()).add(validator in route.after_admin)
        by_reader.append(flags)
    found, read = by_reader
    problems = [
        f"admin route only the {'inventory' if key in found else 'source'} finds: {key[0]} {key[1]}"
        for key in sorted(set(found) ^ set(read)) if key not in differs and key not in unserved
    ]
    problems += [
        f"the readers disagree on a validator after the admin check: {key[0]} {key[1]}"
        for key in sorted(set(found) & set(read)) if found[key] != read[key]
    ]
    problems += [
        f"this listed difference is gone; remove it: {key[0]} {key[1]}"
        for key in sorted(set(differs) - (set(found) ^ set(read)) - unserved)
    ]
    return problems


def routes_serving(method: str, path: str, inventory: list[dict] | None = None) -> list[str]:
    """The inventory's routes (``"METHOD path"``) that answer ``method path``, admin-gated or not.

    Paths are compared as patterns (``_tokens``): a route counts when some request path fits both it and ``path``, so
    a parameter on either side matches any one segment. An ``ALL`` route answers every method.
    """
    listed = _tokens(path)
    return sorted({
        f"{route['method']} {route['path']}"
        for route in (node_routes() if inventory is None else inventory)
        if route["method"].lower() in _answering_methods(method) and _overlap(_tokens(route["path"]), listed)
    })


# Calls that ask whether the caller is an org admin in the Python services.
PYTHON_ADMIN_CHECKS = frozenset({
    "is_request_admin",
    "fetch_caller_role",
    "check_user_is_admin",
    "_check_user_is_admin",
    "_validate_admin_only",
    "_require_admin_for_builtin_availability",
    "_assert_admin_owns_shared_credential",
})
_HTTP_DECORATORS = frozenset(_METHODS)


def _names_called(node: ast.AST) -> set[str]:
    called: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            func = child.func
            if isinstance(func, ast.Name):
                called.add(func.id)
            elif isinstance(func, ast.Attribute) and (
                func.attr in PYTHON_ADMIN_CHECKS
                or (isinstance(func.value, ast.Name) and func.value.id in ("self", "cls"))
            ):
                # Another object's method that shares a name with a function here
                # (graph_provider.get_agent vs the get_agent route) is not that function.
                called.add(func.attr)
            elif isinstance(func, (ast.BoolOp, ast.IfExp)):
                # A call of whichever check is given: ``(check or _check_user_is_admin)(...)``.
                called.update(_names_picked(func) & PYTHON_ADMIN_CHECKS)
    return called


def _names_picked(expr: ast.expr) -> set[str]:
    """The names an expression may evaluate to; the condition of an ``a if test else b`` is not one of them."""
    if isinstance(expr, ast.Name):
        return {expr.id}
    if isinstance(expr, ast.IfExp):
        return _names_picked(expr.body) | _names_picked(expr.orelse)
    if isinstance(expr, ast.BoolOp):
        return set().union(*map(_names_picked, expr.values))
    return set()


def _route_decorator(fn: ast.AST) -> tuple[str, str] | None:
    for deco in getattr(fn, "decorator_list", []):
        if (
            isinstance(deco, ast.Call)
            and isinstance(deco.func, ast.Attribute)
            and deco.func.attr in _HTTP_DECORATORS
            and deco.args
            and isinstance(deco.args[0], ast.Constant)
            and isinstance(deco.args[0].value, str)
        ):
            return deco.func.attr.upper(), deco.args[0].value
    return None


# A line that starts a decorator, and the line that starts the def or class a decorator list ends at.
_PY_DECORATOR_START = re.compile(r"[ \t\f]*@")
_PY_DEF_START = re.compile(r"[ \t\f]*(?:async\s+)?(?:def|class)\b")
# An attribute call of an HTTP method, as _route_decorator reads one. Whitespace, line continuations, comments and the
# parenthesis that closes ``@(router.get)(...)`` may sit between the parts. Possessive, so a failed try never backtracks.
_PY_METHOD_CALL = re.compile(r"\.(?:\s|\\|#[^\n]*+)*+(?:get|post|put|patch|delete)(?:\s|\\|#[^\n]*+|\))*+\(")


def _block_may_route(block: list[str]) -> bool:
    text = "\n".join(block)
    if not text.isascii():
        # Python reads identifiers in NFKC form (a fullwidth ``ｇｅｔ`` is ``get``); ASCII text is already in it.
        text = unicodedata.normalize("NFKC", text)
    return bool(_PY_METHOD_CALL.search(text))


def _may_be_in_a_string(block: list[str]) -> bool:
    """Whether the line after ``block`` may sit inside a string. Only a triple-quoted string, or a backslash that ends
    the line before it, carries a string across lines; a def-like line inside one does not end the decorator list."""
    return block[-1].endswith("\\") or any('"""' in line or "'''" in line for line in block)


def _may_declare_route(text: str) -> bool:
    """False only for a file whose decorators call no HTTP method: such a file has no route. Whatever the scan cannot
    rule out (text that merely looks like a decorator, or a def-like line that may sit in a string)
    only makes the file parsed.

    One pass over the lines: each decorator list, from its first ``@`` line to its def or class (or the end of the
    file), is searched once, so lines that look like decorators but lead nowhere are not rescanned.
    """
    block: list[str] = []
    for line in text.split("\n"):  # not splitlines(): a form feed would split a line
        if block and _PY_DEF_START.match(line):
            if _block_may_route(block) or _may_be_in_a_string(block):
                return True
            block = []
        elif block or _PY_DECORATOR_START.match(line):
            block.append(line)
    return _block_may_route(block)


def discover_python_routes(app_root: Path = PYTHON_APP, prefilter: bool = True) -> dict[str, str]:
    """``"<file under app>::<handler>"`` -> ``"<METHOD> <path>"`` for every FastAPI route handler.

    Only files whose decorators call an HTTP method are parsed (``_may_declare_route``): the tree holds large generated
    modules with none, and parsing them all ran past the unit-test timeout.
    """
    found: dict[str, str] = {}
    for path in sorted(app_root.rglob("*.py")):
        if "/tests/" in str(path):
            continue
        text = path.read_text(encoding="utf-8-sig")
        if prefilter and not _may_declare_route(text):
            continue
        for node in ast.walk(ast.parse(text)):
            route = _route_decorator(node)
            if route:
                found[f"{path.relative_to(app_root).as_posix()}::{node.name}"] = f"{route[0]} {route[1]}"
    return found


def discover_python_admin_handlers(app_root: Path = PYTHON_APP) -> dict[str, str]:
    """``"<file under app>::<handler>"`` -> ``"<METHOD> <path>"`` for every
    FastAPI route handler that reaches an admin check.

    "Reaches" follows calls to other functions in the same module, since the
    check often sits in a shared helper (``_accept_vector_store_job``,
    ``get_validated_connector_instance``) rather than in the handler.
    """
    found: dict[str, str] = {}
    for path in sorted(app_root.rglob("*.py")):
        if "/tests/" in str(path):
            continue
        text = _read(path)
        if not any(name in text for name in PYTHON_ADMIN_CHECKS):
            continue
        tree = ast.parse(text)
        functions = {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        calls = {name: _names_called(fn) for name, fn in functions.items()}
        checking: set[str] = set()
        grew = True
        while grew:
            grew = False
            for name, called in calls.items():
                if name not in checking and called & (PYTHON_ADMIN_CHECKS | checking):
                    checking.add(name)
                    grew = True
        for name, fn in functions.items():
            route = _route_decorator(fn)
            if route and name in checking:
                key = f"{path.relative_to(app_root).as_posix()}::{name}"
                found[key] = f"{route[0]} {route[1]}"
    return found
