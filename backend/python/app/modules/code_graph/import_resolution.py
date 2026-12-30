"""Resolve import specifiers to real files inside the repo.

Runs before every other resolution step: its output *is* the import-evidence
table that decides whether a call edge is trustworthy.

Only intra-repo targets resolve. A specifier that leaves the corpus (``react``,
``os``) has no file to point at, and is reported so the caller can materialise a
shared external node instead.
"""
from __future__ import annotations

import posixpath
import sys
from collections import Counter
from typing import TYPE_CHECKING, Any

from app.modules.code_graph.resolvers import IN_REPO, RESOLVERS
from app.modules.code_graph.symbol_store import Table
from app.modules.code_graph.ts_config import TsConfigs

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.modules.code_graph.symbol_index import SymbolIndex

__all__ = ["ImportResolution", "resolve_import_specifier"]

_JS_EXTENSIONS = (".ts", ".tsx", ".d.ts", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
_JS_INDEX_FILES = tuple(f"index{ext}" for ext in _JS_EXTENSIONS)
# Cython after Python, and its implementation (.pyx) before its declarations (.pxd).
_PY_EXTENSIONS = (".py", ".pyi", ".pyx", ".pxd")
_PY_MODULE_EXTENSIONS = tuple(ext for ext in _PY_EXTENSIONS if ext != ".pyi")
# A package's initializer: Cython compiles `__init__.pyx` as one.
_PY_INITS = tuple(f"__init__{ext}" for ext in _PY_MODULE_EXTENSIONS)
# TypeScript ESM (node16/nodenext/bundler) imports a source by its emitted name:
# `./foo.js` while the repo holds `foo.ts`.
_TS_SOURCE_FOR_EMITTED = {
    ".js": (".ts", ".tsx"), ".jsx": (".tsx",), ".mjs": (".mts",), ".cjs": (".cts",),
}

# `import logging` is the standard library even when the repo has a
# `audit/logging.py`; only a module at a source root could shadow it.
_STDLIB_MODULES = frozenset(getattr(sys, "stdlib_module_names", ()))

# tsconfig/vite path aliases for the source root. A scoped package is
# `@scope/name`, so `@/` and `~/` cannot be one.
_JS_ROOT_ALIASES = ("@/", "~/", "#/")

# Folders a JS/TS monorepo keeps its workspace packages in. `@scope/element`
# is resolved to `<root>/packages/element` only when exactly one such folder
# holds a source entry, so a real npm package never lands on a repo folder.
_JS_WORKSPACE_DIRS = frozenset({"packages", "apps", "libs", "modules"})
_JVM_SOURCE_EXTENSIONS = (".java", ".kt", ".scala", ".groovy")

# Bounded so a cycle of barrel files cannot spin forever.
_MAX_BARREL_HOPS = 8


def _app(table: Any, key: str, item: str) -> None:  # noqa: ANN401
    if hasattr(table, "append"):
        table.append(key, item)
    else:
        table.setdefault(key, []).append(item)


class ImportResolution:
    """Resolves specifiers against the set of file paths present in the repo.

    *index*, when given, is the build's symbol index: a family resolver in
    ``resolvers`` may read it (a PHP `use A\\B\\C` names a class, found by the
    qualified names of the blocks, not by a path). The built-in branches never do.
    """

    def __init__(self, file_paths: set[str], index: SymbolIndex | None = None,
                 ts_configs: TsConfigs | None = None, store: Any = None) -> None:  # noqa: ANN401
        """*file_paths*: every file of the repo; *index*: the build's symbol index, handed to registered resolvers;
        *ts_configs*: the repo's tsconfig/jsconfig settings."""
        self._files = file_paths
        self._index = index
        self._ts_configs = ts_configs if ts_configs is not None else TsConfigs({})
        # Every trailing run of a Python module's path segments -> its files, so
        # an absolute import looks itself up instead of scanning all files with
        # the same basename (every `__init__.py`, per unresolved dotted import,
        # was the quadratic part of a build).
        def table() -> Any:   # in the build's scratch store when it has one, else a plain dict  # noqa: ANN401
            return store.multi(.1) if store is not None else Table()

        self._modules_by_suffix: dict[str, list[str]] = table()
        self._packages_by_suffix: dict[str, list[str]] = table()
        # JVM: `com/acme/Owner` (and every shorter tail) -> source files.
        self._jvm_by_suffix: dict[str, list[str]] = table()
        # JS workspace package name (its folder's name) -> package root folders.
        self._js_workspaces: dict[str, list[str]] = {}
        # Go: package folder -> its non-test files; folders holding a go.mod; and,
        # once learnt from the repo's own imports, each module root's import path.
        self._go_packages: dict[str, list[str]] = table()
        self._go_roots: list[str] = []
        self._go_modules: dict[str, str] = {}
        # True once the repo-wide vote was taken and handed in: later calls to learn_go_modules (a build step that
        # sees only part of the repo's imports) must not replace it.
        self._go_modules_pinned = False
        for path in file_paths:
            if path.endswith(".go"):
                if not path.endswith("_test.go"):
                    _app(self._go_packages, posixpath.dirname(path), path)
                continue
            if path == "go.mod" or path.endswith("/go.mod"):
                self._go_roots.append(posixpath.dirname(path))
                continue
            if path.endswith(_JVM_SOURCE_EXTENSIONS):
                parts = path.rsplit(".", 1)[0].split("/")
                for i in range(len(parts)):
                    _app(self._jvm_by_suffix, "/".join(parts[i:]), path)
                continue
            segments = path.split("/")
            for i in range(len(segments) - 2):
                if segments[i] in _JS_WORKSPACE_DIRS:
                    root = "/".join(segments[: i + 2])
                    roots = self._js_workspaces.setdefault(segments[i + 1], [])
                    if root not in roots:
                        roots.append(root)
                    break
            if posixpath.basename(path) in _PY_INITS:
                module, table = posixpath.dirname(path), self._packages_by_suffix
            elif path.endswith(_PY_MODULE_EXTENSIONS):
                module, table = posixpath.splitext(path)[0], self._modules_by_suffix
            else:
                continue
            parts = module.split("/") if module else []
            for i in range(1, len(parts)):
                _app(table, "/".join(parts[i:]), path)

    # -- python ---------------------------------------------------------

    def _resolve_python(self, specifier: str, from_file: str) -> str | None:
        if specifier.startswith("."):
            depth = len(specifier) - len(specifier.lstrip("."))
            remainder = specifier[depth:]
            base = posixpath.dirname(from_file)
            for _ in range(depth - 1):
                base = posixpath.dirname(base)
            rel = remainder.replace(".", "/")
            candidate = posixpath.normpath(posixpath.join(base, rel)) if rel else base
            return self._python_candidates(candidate)

        rel = specifier.replace(".", "/")
        direct = self._python_candidates(rel)
        if direct:
            return direct
        if rel.split("/", 1)[0] in _STDLIB_MODULES:
            return None
        # Absolute imports are rooted at a source dir (src/, backend/…), so match
        # on the tail of known paths -- but only where the first segment is a
        # top-level package. `audit/logging.py` inside the `app` package is
        # `app.audit.logging`, never `logging`.
        for table, package in ((self._modules_by_suffix, False), (self._packages_by_suffix, True)):
            by_root: dict[str, list[str]] = {}
            for p in table[rel] or ():
                suffix = f"/{rel}/{posixpath.basename(p)}" if package else f"/{rel}{posixpath.splitext(p)[1]}"
                if self._is_source_root(p[: -len(suffix)]):
                    by_root.setdefault(p[: -len(suffix)], []).append(p)
            if len(by_root) == 1:
                # One module per root: `_tree.pyx` and its `_tree.pxd` are one module, read from the .pyx.
                root, paths = next(iter(by_root.items()))
                # A module in the full order (a `.pyi` the suffix index leaves out first), as a relative import finds it.
                match = (min(paths, key=lambda p: _PY_EXTENSIONS.index(posixpath.splitext(p)[1])) if package
                         else self._python_candidates(f"{root}/{rel}"))
                # Only ever drops a match, never makes one: leaving a namespace folder out of an ambiguous set
                # would hand `import asana` to whichever script folder (code-generator/asana.py) is left.
                return None if self._inside_package(root, from_file) else match
        return None

    def _is_source_root(self, directory: str) -> bool:
        return not self._is_package(directory)

    def _is_package(self, directory: str) -> bool:
        return any(f"{directory}/{init}" in self._files for init in _PY_INITS)

    def _inside_package(self, directory: str, from_file: str) -> bool:
        """A source root candidate that is a namespace folder somewhere inside a package (`app/modules/parsers`,
        `app/agents/actions/dropbox`): `import yaml` is never its `yaml/`. The importer's own folder is the
        exception, which a script run or pytest puts on sys.path (`from gcal_fakes import ...`)."""
        parts = directory.split("/")
        return directory != posixpath.dirname(from_file) and any(
            self._is_package("/".join(parts[:i])) for i in range(1, len(parts)))

    def _python_candidates(self, base: str) -> str | None:
        # A package before a same-named Cython module, as Python's finder puts a package before an extension module;
        # `.py`/`.pyi` keep their place before it.
        candidates = (*(f"{base}{ext}" for ext in _PY_EXTENSIONS[:2]), *(f"{base}/{init}" for init in _PY_INITS),
                      *(f"{base}{ext}" for ext in _PY_EXTENSIONS[2:]))
        return next((candidate for candidate in candidates if candidate in self._files), None)

    # -- javascript / typescript ----------------------------------------

    def _resolve_js(self, specifier: str, from_file: str) -> str | None:
        if not specifier.startswith("."):
            for base in self._ts_configs.candidates(specifier, from_file):
                hit = self._js_file(base)
                if hit:
                    return hit
        if specifier.startswith(_JS_ROOT_ALIASES):
            return self._resolve_js_alias(specifier[2:], from_file)
        if not specifier.startswith("."):
            # A bare specifier is a package; in a monorepo it can be one of the repo's own.
            return self._resolve_js_workspace(specifier) if specifier.startswith("@") else None
        base = posixpath.normpath(posixpath.join(posixpath.dirname(from_file), specifier))
        return self._js_file(base)

    def _resolve_js_workspace(self, specifier: str) -> str | None:
        """`@excalidraw/element[/sub]` -> that workspace package's entry or sub-path.

        Reached when no tsconfig `paths` entry placed it; package.json names are not
        read, so the package is matched by folder name, and only when one workspace
        folder of that name holds the target.
        """
        parts = specifier.split("/")
        if len(parts) < 2:
            return None
        rest = "/".join(parts[2:])
        hits = set()
        for root in self._js_workspaces.get(parts[1], ()):
            for base in ((f"{root}/src/{rest}", f"{root}/{rest}") if rest
                         else (f"{root}/src", root)):
                hit = self._js_file(base)
                if hit:
                    hits.add(hit)
                    break
        return hits.pop() if len(hits) == 1 else None

    # -- jvm ------------------------------------------------------------

    def _resolve_jvm(self, specifier: str, from_file: str) -> str | None:
        """`com.acme.Owner` -> the source file whose path ends in com/acme/Owner.

        When copies of the package sit in several source trees (guava/ and
        android/guava/), the one sharing the importer's tree wins, as in a build.
        """
        matches = (self._jvm_by_suffix[specifier.replace(".", "/")] or ())
        if len(matches) <= 1:
            return matches[0] if matches else None
        shared = {m: len(posixpath.commonpath([m, from_file])) for m in matches}
        best = max(shared.values())
        closest = [m for m, n in shared.items() if n == best]
        return closest[0] if len(closest) == 1 else None

    def has_go(self) -> bool:
        return bool(self._go_roots and self._go_packages)

    @property
    def go_modules(self) -> dict[str, str]:
        return dict(self._go_modules)

    def pin_go_modules(self, modules: dict[str, str]) -> None:
        """Fix each go.mod folder's module path to a vote taken over the whole repo (``RepoGlobals``)."""
        self._go_modules = dict(modules)
        self._go_modules_pinned = True

    def learn_go_modules(self, specifiers: Iterable[str]) -> None:
        """Each go.mod folder's module path, by majority over the repo's imports.

        The build sees file paths, not go.mod's text. A module path is the prefix
        that, cut from the repo's own imports, leaves a folder under that go.mod;
        an external import whose tail happens to name a repo folder
        (`k8s.io/api/core/v1` beside `kubernetes/typed/core/v1`) is outvoted.
        """
        if self._go_modules_pinned:
            return
        votes: Counter[tuple[str, str]] = Counter()
        for specifier in set(specifiers):
            parts = specifier.split("/")
            # shortcut: the standard library is told apart by a dotless first
            # element; a dotless module path (`module myapp`) is not resolved.
            if "." not in parts[0]:
                continue
            for root in self._go_roots:
                for i in range(1, len(parts) + 1):
                    folder = posixpath.join(root, *parts[i:]) if i < len(parts) else root
                    if folder in self._go_packages:
                        votes[(root, "/".join(parts[:i]))] += 1
        best: dict[str, tuple[int, list[str]]] = {}
        for (root, module), n in votes.items():
            top, names = best.get(root, (0, []))
            if n > top:
                best[root] = (n, [module])
            elif n == top:
                names.append(module)
        self._go_modules = {root: names[0] for root, (_, names) in best.items() if len(names) == 1}

    def _resolve_go(self, specifier: str) -> str | None:
        """`k8s.io/client-go/tools/cache` -> a file of the repo's tools/cache package."""
        for root, module in self._go_modules.items():
            if specifier == module:
                folder = root
            elif specifier.startswith(module + "/"):
                folder = posixpath.join(root, specifier[len(module) + 1:])
            else:
                continue
            files = self._go_packages.get(folder)
            if files:
                return min(files)
        return None

    def go_import_paths(self, file_path: str) -> set[str]:
        """The import paths that name the package of non-test Go file *file_path* (`_resolve_go` inverted), its
        module's root package included; none for a test file or a folder under no learnt module."""
        folder = posixpath.dirname(file_path)
        if file_path not in self._go_packages.get(folder, ()):
            return set()
        out = set()
        for root, module in self._go_modules.items():
            if folder == root:
                out.add(module)
            elif not root or folder.startswith(root + "/"):
                out.add(f"{module}/{folder[len(root) + 1 if root else 0:]}")
        return out

    def go_package_files(self, file_path: str) -> list[str]:
        """The non-test files of the Go package *file_path* belongs to."""
        return self._go_packages.get(posixpath.dirname(file_path), [])

    def _resolve_js_alias(self, rest: str, from_file: str) -> str | None:
        """`@/lib/http` against the importing file's ancestors, then their `src/`.

        Reached when no tsconfig `paths` entry placed it (none read, or a vite-only
        alias), so the alias root is taken to be the nearest ancestor (or its `src/`)
        that holds the target.
        """
        directory = posixpath.dirname(from_file)
        while True:
            for root in (directory, posixpath.join(directory, "src") if directory else "src"):
                hit = self._js_file(posixpath.normpath(posixpath.join(root, rest)) if root else rest)
                if hit:
                    return hit
            if not directory:
                return None
            directory = posixpath.dirname(directory)

    def _js_file(self, base: str) -> str | None:
        if base in self._files:
            return base
        stem, emitted_ext = posixpath.splitext(base)
        for ext in _TS_SOURCE_FOR_EMITTED.get(emitted_ext, ()):
            if f"{stem}{ext}" in self._files:
                return f"{stem}{ext}"
        for ext in _JS_EXTENSIONS:
            candidate = f"{base}{ext}"
            if candidate in self._files:
                return candidate
        for index_file in _JS_INDEX_FILES:
            candidate = f"{base}/{index_file}"
            if candidate in self._files:
                return candidate
        return None

    # -- public ---------------------------------------------------------

    def resolve(self, specifier: str, from_file: str, family: str | None) -> str | None:
        """The repo file *specifier* imports from *from_file*: a built-in branch, else the family's registered
        resolver; None when it is outside the repo or the family has neither."""
        if not specifier or not from_file:
            return None
        try:
            if family == "py":
                return self._resolve_python(specifier, from_file)
            if family in ("js", None):
                return self._resolve_js(specifier, from_file)
            if family == "jvm":
                return self._resolve_jvm(specifier, from_file)
            if family == "go":
                return self._resolve_go(specifier)
            # Without a resolver for the family, JS rules would only misread its specifiers.
            resolver = RESOLVERS.get(family)
            return resolver(specifier, from_file, self._files, self._index) if resolver else None
        except (ValueError, IndexError):
            return None

    def in_repo(self, specifier: str, from_file: str, family: str | None) -> bool:
        """Whether an unplaced specifier still names repo code, by the family's rule (none: it does not)."""
        check = IN_REPO.get(family or "")
        return bool(check and specifier and from_file and check(specifier, from_file, self._files, self._index))

    def walk_barrel_chain(self, target_file: str,
                          re_exports: dict[str, set[str]]) -> str:
        """Follow `index.ts` re-export hops to the defining module.

        `importer -> barrel -> real_module`: importing from a barrel should
        attribute the dependency to the module that actually defines the symbol.
        Bounded and cycle-safe.
        """
        seen = {target_file}
        current = target_file
        for _ in range(_MAX_BARREL_HOPS):
            onward = re_exports.get(current) or ()
            if len(onward) != 1:
                return current
            nxt = next(iter(onward))
            if nxt in seen:
                return current
            seen.add(nxt)
            current = nxt
        return current


def resolve_import_specifier(specifier: str, from_file: str, family: str | None,
                             file_paths: set[str]) -> str | None:
    return ImportResolution(file_paths).resolve(specifier, from_file, family)
