"""A TransportError raised while handling another error keeps it as its cause.

The failure classifiers read ``__cause__`` only (an implicit context may be an unrelated bug). A TransportError raised
inside an ``except`` block without ``from`` loses the provider error it reports, and its failure reads as unknown.
"""

from __future__ import annotations

import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[4]  # backend/python
_SOURCES = [*(_ROOT / "app").rglob("*.py"), *(_ROOT / "harness_core").rglob("*.py")]


def _transport_raises_in_handlers(tree: ast.AST) -> list[ast.Raise]:
    return [
        node
        for handler in ast.walk(tree)
        if isinstance(handler, ast.ExceptHandler)
        for node in ast.walk(handler)
        if isinstance(node, ast.Raise)
        and isinstance(node.exc, ast.Call)
        and getattr(node.exc.func, "id", getattr(node.exc.func, "attr", None)) == "TransportError"
    ]


def test_every_transport_error_raised_in_a_handler_keeps_its_cause() -> None:
    lost = [
        f"{path.relative_to(_ROOT)}:{node.lineno}"
        for path in _SOURCES
        if "TransportError" in (text := path.read_text(encoding="utf-8-sig"))
        for node in _transport_raises_in_handlers(ast.parse(text))
        if node.cause is None
    ]
    assert not lost, f"TransportError raised in an except block without `from`: {lost}"


def test_the_check_sees_the_raise_sites_it_guards() -> None:
    sites = sum(
        len(_transport_raises_in_handlers(ast.parse(p.read_text(encoding="utf-8-sig"))))
        for p in _SOURCES
        if "TransportError" in p.read_text(encoding="utf-8-sig")
    )
    assert sites >= 3
