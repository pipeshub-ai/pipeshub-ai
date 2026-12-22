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
_PATH_CONST = re.compile(r"\b(?:export\s+)?const\s+([A-Z][A-Z0-9_]*)\s*=\s*'([^']+)'\s*;")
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


def _path_constants(sources: list[Path]) -> dict[str, str]:
    """String constants a mount can name as its prefix. A name given two
    values in different files is left out, so its mounts stay unread."""
    values: dict[str, set[str]] = {}
    for path in sources:
        for match in _PATH_CONST.finditer(_strip_comments(path.read_text(encoding="utf-8"))):
            values.setdefault(match.group(1), set()).add(match.group(2))
    return {name: next(iter(found)) for name, found in values.items() if len(found) == 1}


def router_mounts(node_src: Path = NODE_SRC) -> dict[str, set[str]]:
    """Router factory name -> every prefix the app mounts it at.

    Most routers are mounted in ``app.ts``, but a module may mount its own on
    the app it is handed, and a plug-in mounts its own through its context,
    so every source file is read. A prefix may be a string constant; one that
    cannot be resolved is not recorded.
    """
    sources = _sources(node_src)
    constants = _path_constants(sources)
    mounts: dict[str, set[str]] = {}
    for path in sources:
        text = path.read_text(encoding="utf-8")
        if "app.use(" not in text:
            continue
        for match in _MOUNT.finditer(text):
            line = text[text.rfind("\n", 0, match.start()) + 1:match.start()].lstrip()
            # Not _strip_comments: app.ts has a `//` comment holding `/*`, which
            # it reads as a block comment that blanks most mounts. A mount quoted
            # in a doc comment is skipped here instead.
            if line.startswith(("*", "//", "/*")):
                continue
            prefix = match.group(1) or constants.get(match.group(2))
            if prefix is not None:
                mounts.setdefault(match.group(3), set()).add(prefix)
    for path in sources:
        text = path.read_text(encoding="utf-8")
        if "ctx.useRouter(" not in text:
            continue
        imported = {name.strip(): module for names, module in _IMPORT.findall(text) for name in names.split(",")}
        for name in _PLUGIN_MOUNT.findall(_strip_comments(text)):
            routes_module = (path.parent / f"{imported[name]}.ts") if name in imported else None
            if name not in constants or routes_module is None or not routes_module.is_file():
                continue
            for factory in _FACTORY.findall(routes_module.read_text(encoding="utf-8")):
                mounts.setdefault(factory, set()).add(constants[name])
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
        text = _strip_comments(path.read_text(encoding="utf-8"))
        imported = {name.strip(): module for names, module in _IMPORT.findall(text) for name in names.split(",")}
        for called, factory in _HANDED.findall(text):
            routes_module = (path.parent / f"{imported[called]}.ts") if called in imported else None
            if routes_module is None or not routes_module.is_file():
                continue
            pairs += [(factory, own) for own in _FACTORY.findall(routes_module.read_text(encoding="utf-8")) if own != factory]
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
    text = _strip_comments(path.read_text(encoding="utf-8"))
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
        text = path.read_text(encoding="utf-8")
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


# Any route a router registers, every method included (``all``).
_ANY_ROUTE_CALL = re.compile(r"\brouter\s*\.\s*(get|post|put|patch|delete|all)\s*\(")
_MOUNT_CALL = re.compile(r"\b(?:app\.use|ctx\.useRouter)\(")
_FACTORY_NAME = re.compile(r"\b(create\w+Router)\b")


def _unread_mounts(sources: list[Path], constants: dict[str, str]) -> set[str]:
    """Router factories mounted at least once at a prefix that cannot be read: a mount whose first argument is not a
    string or a string constant names them, or a plug-in mounts their module at a constant this tree gives no one value."""
    unread: set[str] = set()
    for path in sources:
        text = path.read_text(encoding="utf-8")
        if "app.use(" not in text and "ctx.useRouter(" not in text:
            continue
        imported = {name.strip(): module for names, module in _IMPORT.findall(text) for name in names.split(",")}
        for match in _MOUNT_CALL.finditer(text):
            line = text[text.rfind("\n", 0, match.start()) + 1:match.start()].lstrip()
            if line.startswith(("*", "//", "/*")):
                continue
            args = _call_arguments(text, match.end() - 1)
            # The prefixes router_mounts reads: a single-quoted string or a string constant.
            if args and (re.fullmatch(r"'[^']+'", args[0]) or args[0] in constants):
                continue
            unread.update(_FACTORY_NAME.findall(",".join(args)))
            module = imported.get(args[0]) if match.group(0).startswith("ctx") and args else None
            routes_module = (path.parent / f"{module}.ts") if module else None
            if routes_module is not None and routes_module.is_file():
                unread.update(_FACTORY.findall(routes_module.read_text(encoding="utf-8")))
    for factory, own in _handoffs(sources):
        if own in unread:
            unread.add(factory)
    return unread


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
    for segment in _TEMPLATE_PART.sub("\0", path).split("/"):
        if not segment:
            continue
        if any(mark in segment for mark in ("\0", "*", "(", "?")):
            tokens.append(_ANY)
        elif segment.startswith((":", "{")):
            tokens.append(_ONE)
        else:
            # Express matches paths without regard to case (its routers' default, which this API keeps).
            tokens.append(("lit", segment.lower()))
    return tuple(tokens)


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


@functools.lru_cache(maxsize=8)
def _route_index(node_src: Path) -> tuple[tuple[str, str | None, frozenset[str] | None, str], ...]:
    """(method, own path or None if unread, the read prefixes it is pinned to or None, source) of every route."""
    sources = _sources(node_src)
    constants = _path_constants(sources)
    mounts = router_mounts(node_src)
    unread = _unread_mounts(sources, constants)
    replaced = replaced_router_factories(node_src)
    texts = {source: _strip_comments(source.read_text(encoding="utf-8")) for source in sources}
    # A router mounted on another router's sub-path (``router.use('/links', createLinkRouter(...))``) is served at
    # every prefix of that router joined to the sub-path.
    nested: dict[str, set[tuple[str, str]]] = {}
    for text in texts.values():
        for factory, start, end in _factory_spans(text):
            for match in _ROUTE_CALL.finditer(text, start, end):
                if match.group(1) != "use":
                    continue
                args = _call_arguments(text, match.end() - 1)
                children = _FACTORY_NAME.findall(",".join(args[1:]))
                literal = _STRING.match(args[0]) if args else None
                sub = literal.group(2) if literal else constants.get(args[0]) if args else None
                if sub is not None and "${" in sub:
                    sub = None
                for child in children:
                    if sub is None:
                        unread.add(child)
                    else:
                        nested.setdefault(child, set()).add((factory, sub))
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

    index = []
    for source, text in texts.items():
        spans = _factory_spans(text)
        # Text ahead of the first factory belongs to none: a helper that adds routes to a router it is handed.
        for factory, start, end in [(None, 0, spans[0][1] if spans else len(text)), *spans]:
            if factory in replaced:
                continue
            pinned = prefixes(factory) if factory else None
            for match in _ANY_ROUTE_CALL.finditer(text, start, end):
                args = _call_arguments(text, match.end() - 1)
                literal = _STRING.match(args[0]) if args else None
                own = literal.group(2) if literal else constants.get(args[0]) if args else None
                index.append((match.group(1), own, pinned, _source(source)))
    return tuple(index)


def _answering_methods(method: str) -> frozenset[str]:
    """The route methods, lower case, that answer a request: its own, ``all``, and for HEAD also GET (Express serves a
    HEAD request with a GET route when no HEAD route matches)."""
    method = method.lower()
    return frozenset({method, "all", *(("get",) if method == "head" else ())})


def routes_serving_in_source(method: str, path: str, node_src: Path = NODE_SRC) -> list[str]:
    """The source files with a route, admin-gated or not, that may answer ``method path``.

    A route of a router mounted only at prefixes that were read matches when one of them joined to its path is
    ``path``. Any other route (its router has an unread mount or none, it is added outside a router factory, or its
    path is a name that is not a string constant) matches when it could be ``path`` under some prefix: its path is
    ``/``, ``path`` ends with it, or it cannot be read. Paths are compared as patterns (``_tokens``): they match when
    some path fits both, so a parameter on either side matches any one segment. What the reader cannot pin down reads
    as served, never as gone.

    Kept only as a cross-check of ``routes_serving``, which reads the route inventory, until it is deleted (issue
    #8323): it cannot prove GET or POST routes unserved, since a few routers have a root, template or unreadable path
    behind a mount it does not follow.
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
    return called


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
        text = path.read_text(encoding="utf-8")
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
