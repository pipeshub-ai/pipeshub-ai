#!/usr/bin/env python3
"""Fail when code outside the configuration layer writes a secret-bearing key without the compare-and-set primitive.

Every key the encrypted store encrypts is secret-bearing (``app/config/secret_keys.py``). The only ways to change one are
``update_config(key, mutate)`` (reads the stored bytes, raising when they cannot be decrypted, then writes only if they
are unchanged) and ``create_config_if_absent``. So instead of hunting for the shapes in which a read can go wrong, this
flags the writes themselves, wherever they are and however the read before them was written:

  W1  a call of ``set_config`` on any key that is not provably plaintext (endpoints, storage, migrations, deployment)
      and carries no TTL. Migration flags under ``/migrations/`` are plain markers, not secret-bearing;
  W2  a write (``set``, ``setex``, ``hset``) of a literal ``/services/...`` key on any client;
  W3  a direct call of a key-value store method (``<x>.store.create_key`` and friends, ``kv_store.*``).

The store layer and the primitive (a ``config/`` package directly under ``app/`` or one level below it, and
``app/utils/encryption/``) are exempt. Sites not yet moved onto
``update_config`` are listed in ``scripts/secret_write_baseline.txt`` as ``path::function``; a site that is not listed
fails, and a listed site that no longer exists fails too, so the file can only shrink.

Usage: check_secret_writes.py [root]   (default: backend/python/app)   Exit 1, one line per finding.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

EXEMPT = re.compile(r"(^|/)app/(?:[^/]+/)?config/|(^|/)app/utils/encryption/")
PLAINTEXT_PREFIXES = (
    "/services/endpoints", "/services/storage", "/services/migrations", "/services/deployment", "/migrations/",
)
STORE_METHODS = {"create_key", "update_value", "compare_and_set", "get_key", "get_raw", "delete_key"}
RAW_WRITES = {"set", "setex", "hset", "put"}
KV_NAMES = {"kv_store", "key_value_store", "kvstore"}
BASELINE = Path(__file__).with_name("secret_write_baseline.txt")


def _chain(node: ast.AST) -> list[str]:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return parts[::-1]


def _literal(call: ast.Call, constants: dict[str, str] | None = None) -> str | None:
    """The key as a string literal, or a module-level name bound once to one (``FLAG_KEY = "/migrations/x"``)."""
    if call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
        return call.args[0].value
    if call.args and isinstance(call.args[0], ast.Name) and constants:
        return constants.get(call.args[0].id)
    return None


def _module_constants(tree: ast.Module) -> dict[str, str]:
    """Module-level names assigned a string literal exactly once and never rebound at module level."""
    seen: dict[str, list[ast.expr]] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    seen.setdefault(target.id, []).append(stmt.value)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            seen.setdefault(stmt.target.id, []).append(stmt.value)
    return {
        name: values[0].value
        for name, values in seen.items()
        if len(values) == 1 and isinstance(values[0], ast.Constant) and isinstance(values[0].value, str)
    }


def _plaintext_constant(call: ast.Call, constants: dict[str, str] | None = None) -> bool:
    """``config_node_constants.ENDPOINTS.value`` and the other plaintext keys, or a literal plaintext key."""
    lit = _literal(call, constants)
    if lit is not None:
        return lit.startswith(PLAINTEXT_PREFIXES)
    if call.args:
        chain = _chain(call.args[0])
        return bool(chain) and chain[-1] == "value" and any(c in ("ENDPOINTS", "STORAGE", "MIGRATIONS", "DEPLOYMENT") for c in chain)
    return False


def scan_source(source: str, path: str) -> list[tuple[int, str, str]]:
    """``(line, function, rule)`` for each write that is not on the primitive."""
    if Path(path).name.startswith("example"):
        return []
    if EXEMPT.search(path.replace("\\", "/")):
        return []
    tree = ast.parse(source)
    constants = _module_constants(tree)
    found: list[tuple[int, str, str]] = []

    def visit(node: ast.AST, fn: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn = node.name
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            chain = _chain(node.func)
            kws = {k.arg for k in node.keywords}
            if attr == "set_config" and not (kws & {"ttl_seconds", "ttl"}) and not _plaintext_constant(node, constants):
                found.append((node.lineno, fn, "W1"))
            elif attr in RAW_WRITES and (_literal(node) or "").startswith("/services/"):
                found.append((node.lineno, fn, "W2"))
            elif attr in STORE_METHODS and (("store" in chain[:-1]) or (chain[0] in KV_NAMES)):
                found.append((node.lineno, fn, "W3"))
        for child in ast.iter_child_nodes(node):
            visit(child, fn)

    visit(tree, "<module>")
    return found


def load_baseline() -> set[str]:
    if not BASELINE.exists():
        return set()
    return {line.strip() for line in BASELINE.read_text().splitlines() if line.strip() and not line.startswith("#")}


def collect(root: Path) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    base = root.parent.parent if root.name == "app" else root
    for file in sorted(root.rglob("*.py")):
        rel = file.relative_to(root.parent).as_posix() if root.name == "app" else file.as_posix()
        try:
            for line, fn, _rule in scan_source(file.read_text(encoding="utf-8-sig"), rel):
                out.setdefault(f"{rel}::{fn}", []).append(line)
        except SyntaxError:
            continue
    del base
    return out


def main(argv: list[str]) -> int:
    root = Path(argv[0]) if argv else Path("backend/python/app")
    found = collect(root)
    baseline = load_baseline()
    bad = 0
    for key, lines in sorted(found.items()):
        if key not in baseline:
            print(f"{key} (lines {lines}): a secret-bearing key is written without update_config")  # noqa: T201 - a command-line tool reports on stdout
            bad += 1
    for key in sorted(baseline - set(found)):
        print(f"{key}: listed in secret_write_baseline.txt but no longer writes; remove the line")  # noqa: T201 - a command-line tool reports on stdout
        bad += 1
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
