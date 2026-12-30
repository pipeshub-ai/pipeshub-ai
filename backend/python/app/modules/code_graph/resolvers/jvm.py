"""JVM (Java, Kotlin): a file sees the types of its own package without an import.

The package is read from the path: the folder with its source root (`src/`, `src/main/kotlin/`, `src/test/java/`)
dropped, so a test sees its package's main types (Maven/Gradle layout) and two source roots of one package are one.
shortcut: the path, not the `package` header; a file outside the convention sees only its folder. Kotlin imports are
only read to drop the package's type when a file explicitly imports another package's (a star import does not), so
a match in another module (the path before `src/`) is still a guess: `in_other_module` makes it INFERRED.
Scala and Groovy keep the name lookup (a Scala class body's calls are attributed to the file, so a type found here
would give a wrong source).
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

from app.config import file_types
from app.modules.parsers.code_parser.languages import kotlin

if TYPE_CHECKING:
    from app.modules.code_graph.symbol_index import SymbolIndex

# What precedes the package path: up to the last `src/`, and a source set's `main/java/` after it.
_SOURCE_ROOT = re.compile(r"^(?:.*/)?src/(?:[^/]+/(?:java|kotlin)/)?")
_JVM = tuple(f".{ext}" for key in ("java", "kt") for ext in file_types.by_extension(key).extensions)


def _package_key(path: str) -> str:
    folder = path.rpartition("/")[0] + "/"
    return _SOURCE_ROOT.sub("", folder, count=1)


def _module_root(path: str) -> str:
    """`svc-a/src/main/kotlin/com/acme/X.kt` -> `svc-a/`: the path before the last `src/` (its folder without one)."""
    head, sep, _ = f"/{path.rpartition('/')[0]}/".rpartition("/src/")
    return head if sep else path.rpartition("/")[0]


def package_types(index: SymbolIndex, file_path: str, name: str, qualifier: str | None = None) -> list[str]:
    """The types named *name* in *file_path*'s package (one to act on; several are left to the caller).

    Written as `Outer.Name` (the call's *qualifier*, else how the file's table says it writes the type): only a
    `Name` nested in an `Outer`; written bare: only a top-level one (another class's nested `Name` needs its
    outer name or an import). A package-qualified `com.acme.Name` must name this package. Two matches in different
    modules: the caller's own module's."""
    if not file_path.endswith(_JVM):
        return []
    key = _package_key(file_path)
    table = index.type_table_by_record[index.record_by_file[file_path] or ""] or {}
    imported = table.get(f"{kotlin.IMPORTED}{name}")
    if imported is not None and imported.replace(".", "/") != f"{key}{name}":
        return []   # Kotlin: an explicit import of another type (another package's, or `Other as Name`) beats the package
    if qualifier is not None:
        outer = qualifier[:-len(name) - 1] if qualifier.endswith(f".{name}") else ""
    else:
        outer = table.get(f"{kotlin.QUALIFIED}{name}")
        if outer == "":
            return []   # written several ways in the file
    # `com.acme.Holder.Builder`: the package (lowercase segments, which must be this one), then the enclosing types.
    segments = outer.split(".") if outer else []
    package = [s for s in segments if s[:1].islower()]
    enclosing = segments[len(package):]
    if package and (segments[:len(package)] != package or "/".join(package) + "/" != key):
        return []
    found = [cid for cid in index.type_candidates(name)
             if (row := index.rows[cid]) is not None and row.file_path.endswith(_JVM) and _package_key(row.file_path) == key
             and _enclosing_names(index, row.parent_block_id) == enclosing]
    own = [cid for cid in found if not in_other_module(file_path, index.rows[cid].file_path)]
    return own if len(found) > 1 and own else found


def _enclosing_names(index: SymbolIndex, parent: str | None) -> list[str]:
    """The names of the types a type is nested in, outermost first; none for a top-level one."""
    names: list[str] = []
    while parent and parent in index.type_blocks and (row := index.rows[parent]) is not None:
        names.insert(0, row.name or "")
        parent = row.parent_block_id
    return names


def in_other_module(file_path: str, other: str) -> bool:
    """Whether *other* (a type `package_types` found for *file_path*) is in another Gradle/Maven module."""
    return _module_root(file_path) != _module_root(other)
