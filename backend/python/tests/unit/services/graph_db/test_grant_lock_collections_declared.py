"""A caller that begins its own transaction to write grants declares the grant lock's collections.

On ArangoDB every write of a grant (an add, a replace, a revoke) first writes its lock documents (``common.grant_locks``), in apps and
organizations, and a stream transaction refuses a write to a collection it did not declare ("unregistered collection used in
transaction"). So a ``begin_transaction`` whose literal write list names permission also names ``LOCK_COLLECTIONS`` (or apps and
organizations). The template clone, which writes the new template's owner grant, did not, and
failed on ArangoDB. The agent delete names permission too and is held to the same rule. The Neo4j and PostgreSQL providers take no
lock documents and are not read.
"""
from __future__ import annotations

import ast
import subprocess
from pathlib import Path

from app.services.graph_db.common.grant_locks import LOCK_COLLECTIONS

APP = Path(__file__).resolve().parents[4] / "app"
NOT_LOCKING = ("services/graph_db/neo4j/", "services/graph_db/postgres/")


def _names(node: ast.expr) -> set[str]:
    """What a write-list element names: a collection constant's attribute, a string, or a starred name."""
    if isinstance(node, ast.Starred):
        return _names(node.value)
    if isinstance(node, ast.Attribute):
        return {node.attr} | _names(node.value)
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    return set()


def _callers() -> list[Path]:
    """The files that begin a transaction (git grep, which reads the tree in a moment; every file where git is not there)."""
    try:
        found = subprocess.run(["git", "grep", "-l", "begin_transaction(", "--", "*.py"], cwd=APP, capture_output=True, text=True, check=True)
        return sorted(APP / line for line in found.stdout.splitlines())
    except (OSError, subprocess.CalledProcessError):
        return sorted(APP.rglob("*.py"))


def _undeclared() -> list[str]:
    out = []
    for path in _callers():
        rel = path.relative_to(APP).as_posix()
        text = path.read_text(encoding="utf-8-sig")
        if rel.startswith(NOT_LOCKING) or "begin_transaction(" not in text:
            continue
        for call in ast.walk(ast.parse(text)):
            if not (isinstance(call, ast.Call) and getattr(call.func, "attr", getattr(call.func, "id", None)) == "begin_transaction"):
                continue
            write = next((k.value for k in call.keywords if k.arg == "write"), None)
            if not isinstance(write, ast.List):
                continue
            named = set().union(*(_names(e) for e in write.elts)) if write.elts else set()
            if not ({"PERMISSION", "permission"} & named):
                continue
            if "LOCK_COLLECTIONS" in named or {"APPS", "ORGS"} <= named or {"apps", "organizations"} <= named:
                continue
            out.append(f"{rel}:{call.lineno}")
    return out


def test_the_lock_collections_are_the_lock_documents_collections() -> None:
    assert LOCK_COLLECTIONS == ("apps", "organizations")


def test_every_transaction_that_writes_grants_declares_the_lock_collections() -> None:
    assert _undeclared() == []
