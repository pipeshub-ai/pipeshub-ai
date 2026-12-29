"""Every call of the row store in the package fits the present interface, and so does every stand-in for it.

A test that fakes the store cannot see a call the real one refuses.
"""
from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from app.connectors.core.base.data_store.graph_data_store import GraphTransactionStore
from app.services.graph_db.ingest_rows import IngestRows
from tests.unit.connectors.sources.custom_source import test_router

PACKAGE = Path(__file__).resolve().parents[5] / "app/connectors/sources/custom_source"
ROW_STORES = {"rows", "store", "self._rows"}


def _methods(cls: type) -> dict[str, inspect.Signature]:
    return {
        name: inspect.signature(member)
        for name, member in vars(cls).items()
        if not name.startswith("_") and inspect.isfunction(member)
    }


ROWS = _methods(IngestRows)
# The same calls made on a graph transaction: ``tx.move_ingest_upload(...)``.
ON_A_TRANSACTION = {name: sig for name, sig in _methods(GraphTransactionStore).items() if "_ingest_" in name}


def calls(source: str) -> list[tuple[str, ast.Call, inspect.Signature]]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        name, receiver = node.func.attr, ast.unparse(node.func.value)
        signature = ON_A_TRANSACTION.get(name) or (ROWS.get(name) if receiver in ROW_STORES else None)
        if signature is not None:
            found.append((f"{receiver}.{name}", node, signature))
    return found


def fault(call: ast.Call, signature: inspect.Signature) -> str | None:
    """Why the call does not fit; a call that spreads its arguments cannot be told and passes."""
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
        return None
    try:
        signature.bind(None, *call.args, **{k.arg: k.value for k in call.keywords})
    except TypeError as e:
        return str(e)
    return None


def test_every_call_of_the_row_store_fits_its_signature() -> None:
    checked, wrong = 0, []
    for path in sorted(PACKAGE.rglob("*.py")):
        for name, call, signature in calls(path.read_text(encoding="utf-8")):
            checked += 1
            if why := fault(call, signature):
                wrong.append(f"{path.name}:{call.lineno} {name}: {why}")
    assert checked, f"no call found under {PACKAGE}"
    assert not wrong, "\n".join(wrong)


@pytest.mark.parametrize("source", [
    "store.read_details(tx, org, ids)",
    "self._rows.read_rows(tx, org, ids)",
    "tx.delete_ingest_rows(org, ids)",
])
def test_control_a_call_that_does_not_fit_is_found(source: str) -> None:
    ((_, call, signature),) = calls(source)
    assert fault(call, signature)


@pytest.mark.parametrize("fake", [test_router.Rows])
def test_a_stand_in_takes_what_the_row_store_takes(fake: type) -> None:
    for name, signature in _methods(fake).items():
        if name in ROWS:
            assert list(signature.parameters) == list(ROWS[name].parameters), name
