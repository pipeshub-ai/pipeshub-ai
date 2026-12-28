"""Every keyword a connector or service passes to a record model is a field of that model.

Record models ignore unknown keywords (pydantic's default), so a misspelt field is dropped without an error: Salesforce
tasks passed ``due_date_timestamp=`` and stored no due date. Forbidding extras on ``Record`` would turn every
such slip into a failed sync, and records are also built from stored documents and ``**`` mappings the AST cannot see,
so a refused key there would fail a sync at run time. This check reads the source instead: each call, by name, of a
record class imported from ``app.models.entities``.
"""

from __future__ import annotations

import ast
from pathlib import Path

from app.models import entities

APP = Path(__file__).resolve().parents[3] / "app"
ENTITIES_MODULE = "app.models.entities"

RECORD_CLASSES = {
    name: cls for name, cls in vars(entities).items()
    if isinstance(cls, type) and issubclass(cls, entities.Record)
}


def _record_names_imported(tree: ast.Module) -> dict[str, type]:
    """Local name -> record class, for the record classes this module imports from the entities module."""
    names: dict[str, type] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == ENTITIES_MODULE:
            for alias in node.names:
                if alias.name in RECORD_CLASSES:
                    names[alias.asname or alias.name] = RECORD_CLASSES[alias.name]
    return names


def unknown_record_keywords(source: str, path: str, *, defined_here: dict[str, type] | None = None) -> list[str]:
    """``path:line Class(keyword=)`` for each keyword a record constructor call names that the model does not declare."""
    tree = ast.parse(source)
    classes = {**_record_names_imported(tree), **(defined_here or {})}
    found: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in classes):
            continue
        fields = classes[node.func.id].model_fields
        found.extend(
            f"{path}:{node.lineno} {node.func.id}({kw.arg}=)"
            for kw in node.keywords
            if kw.arg is not None and kw.arg not in fields
        )
    return found


def test_the_check_finds_a_misspelt_field() -> None:
    source = (
        "from app.models.entities import TicketRecord as T\n"
        "T(record_name='x', due_date_timestamp=1)\n"
        "T(record_name='x', due_date=1, **extra)\n"
    )
    assert unknown_record_keywords(source, "m.py") == ["m.py:2 T(due_date_timestamp=)"]


def test_a_class_of_the_same_name_from_elsewhere_is_not_checked() -> None:
    source = "from somewhere import TicketRecord\nTicketRecord(anything=1)\n"
    assert unknown_record_keywords(source, "m.py") == []


def test_every_record_constructor_in_app_names_only_declared_fields() -> None:
    found: list[str] = []
    for path in sorted(APP.rglob("*.py")):
        source = path.read_text(encoding="utf-8-sig")
        defined_here = RECORD_CLASSES if path == APP / "models" / "entities.py" else None
        # Parsing all of app/ exceeds the 30 s test timeout; only files naming the module can import from it.
        if defined_here is None and ENTITIES_MODULE not in source:
            continue
        found.extend(unknown_record_keywords(source, str(path.relative_to(APP.parent)), defined_here=defined_here))
    assert found == []
