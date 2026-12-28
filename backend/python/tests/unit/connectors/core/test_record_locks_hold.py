"""A record save locks the stored rows before it reads them. The lock ends with the statement that takes it unless the
transaction is a real one, which every block that saves has to ask for: Neo4j can be set to commit each statement
(``NEO4J_EXPLICIT_TRANSACTIONS=false``)."""
import ast
from pathlib import Path

import app
from app.connectors.core.base.data_processor import data_source_entities_processor

# What takes the lock, or relies on it.
_LOCKS = {"lock_stored_records", "_process_record", "batch_upsert_records", "upsert_record_under_parent"}
_OPENS = {"transaction", "_sync_transaction"}


def _blocks_that_save() -> list[tuple[str, str]]:
    """``(where, the explicit argument)`` of every transaction block in the app that saves a record."""
    root = Path(app.__file__).parent
    found = []
    for path in sorted(root.rglob("*.py")):
        source = path.read_text(encoding="utf-8-sig")
        # Parsing all of app/ takes longer than the test timeout.
        if not any(name in source for name in _LOCKS):
            continue
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.AsyncWith):
                continue
            called = {
                call.func.attr for statement in node.body for call in ast.walk(statement)
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
            }
            if not called & _LOCKS:
                continue
            for item in node.items:
                opened = item.context_expr
                if isinstance(opened, ast.Call) and isinstance(opened.func, ast.Attribute) and opened.func.attr in _OPENS:
                    explicit = next((ast.unparse(k.value) for k in opened.keywords if k.arg == "explicit"), "not given")
                    found.append((f"{path.relative_to(root)}:{node.lineno}", explicit))
    return found


def test_every_block_that_saves_a_record_opens_a_real_transaction() -> None:
    blocks = _blocks_that_save()

    assert len(blocks) >= 7, blocks
    assert [block for block in blocks if block[1] not in ("True", "_SLICE_EXPLICIT")] == []
    assert data_source_entities_processor._SLICE_EXPLICIT is True
