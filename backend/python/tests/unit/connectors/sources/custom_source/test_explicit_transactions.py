"""Every transaction of a custom source asks for a real one, so that its row locks hold until it ends.

Without ``explicit=True`` a block follows NEO4J_EXPLICIT_TRANSACTIONS, and where that is false each statement commits
on its own.
"""

from __future__ import annotations

import ast
from pathlib import Path

from app.connectors.sources import custom_source

_OPENERS = {"transaction", "begin_transaction", "execute_in_transaction"}


def _implicit(source: str) -> list[int]:
    """Lines that open a transaction without ``explicit=True``."""
    return [
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _OPENERS
        and not any(k.arg == "explicit" and isinstance(k.value, ast.Constant) and k.value.value is True for k in node.keywords)
    ]


def test_the_guard_finds_a_transaction_that_does_not_ask() -> None:
    assert _implicit("async with store.transaction() as tx:\n    pass\n") == [1]
    assert _implicit("tx = await graph.begin_transaction(read=[], write=[])") == [1]
    assert _implicit("await store.execute_in_transaction(work, explicit=False)") == [1]
    assert _implicit("async with store.transaction(explicit=True) as tx:\n    pass\n") == []


def test_every_transaction_of_a_custom_source_is_an_explicit_one() -> None:
    package = Path(custom_source.__file__).parent
    found = [
        f"{path.relative_to(package)}:{line}"
        for path in sorted(package.rglob("*.py"))
        for line in _implicit(path.read_text(encoding="utf-8"))
    ]
    assert found == []
