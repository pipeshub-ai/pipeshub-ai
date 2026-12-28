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
    if imported is not None and f"{imported.replace('.', '/')}/" != key:
        return []   # Kotlin: an explicit import of another package's type beats the package
    if qualifier is not None:
        outer = qualifier[:-len(name) - 1] if qualifier.endswith(f".{name}") else ""
    else:
        outer = table.get(f"{kotlin.QUALIFIED}{name}")
        if outer == "":
            return []   # written several ways in the file
    enclosing = outer.rpartition(".")[2] if outer else None
    if enclosing and enclosing[:1].islower():
        if f"{outer.replace('.', '/')}/" != key:
            return []
        enclosing = None
    found = [cid for cid in index.type_candidates(name)
             if (row := index.rows[cid]) is not None and row.file_path.endswith(_JVM) and _package_key(row.file_path) == key
             and _enclosing_name(index, row.parent_block_id) == enclosing]
    own = [cid for cid in found if not in_other_module(file_path, index.rows[cid].file_path)]
    return own if len(found) > 1 and own else found


def _enclosing_name(index: SymbolIndex, parent: str | None) -> str | None:
    """The name of the type a type is nested in, None for a top-level one."""
    row = index.rows[parent] if parent and parent in index.type_blocks else None
    return row.name if row is not None else None


def in_other_module(file_path: str, other: str) -> bool:
    """Whether *other* (a type `package_types` found for *file_path*) is in another Gradle/Maven module."""
    return _module_root(file_path) != _module_root(other)
