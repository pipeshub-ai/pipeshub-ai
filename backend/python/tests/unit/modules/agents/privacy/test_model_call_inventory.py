"""The model call inventory (`MODEL_CALL_SITES`) matches the model calls in the code.

A call site the inventory does not record escapes it: nobody decided how that call relates to an answer's label.
"""

from __future__ import annotations

import ast
from pathlib import Path

from app.modules.agents.privacy import inventory
from app.modules.agents.privacy.inventory import (
    MODEL_CALL_SITES,
    SCOPED_SITES,
    SiteClass,
    scan_model_calls,
)
from tests.support import edition_defaults

ROOT = Path(inventory.__file__).resolve().parents[4]
INVENTORY = "app/modules/agents/privacy/inventory.py"


def _drift(found: dict[str, int], recorded: dict[str, int]) -> list[str]:
    missing = [
        f"{path}: {found[path]} model call(s), not in MODEL_CALL_SITES. Read each call, add an entry with its "
        f"SiteClass, calls={found[path]} and why; a call that is not a model call is SiteClass.NOT_MODEL."
        for path in sorted(found.keys() - recorded.keys())
    ]
    extra = [
        f"{path}: in MODEL_CALL_SITES, but the scanner finds no model call there. Remove the entry."
        for path in sorted(recorded.keys() - found.keys())
    ]
    miscounted = [
        f"{path}: MODEL_CALL_SITES records calls={recorded[path]}, the scanner finds {found[path]}. Read the "
        f"calls, check the entry's SiteClass still fits each one, and set calls={found[path]}."
        for path in sorted(found.keys() & recorded.keys())
        if found[path] != recorded[path]
    ]
    return [*missing, *extra, *miscounted]


def test_the_inventory_records_every_model_call_and_no_other() -> None:
    found = scan_model_calls(ROOT, exclude=edition_defaults.model_call_dirs_extra())
    recorded = {path: site.calls for path, site in MODEL_CALL_SITES.items()}
    problems = _drift(found, recorded)
    assert not problems, f"{INVENTORY} disagrees with the code:\n" + "\n".join(problems)


def test_drift_names_missing_extra_and_miscounted_files() -> None:
    problems = _drift({"a.py": 1, "b.py": 3}, {"b.py": 2, "c.py": 1})
    assert [line.split(":")[0] for line in problems] == ["a.py", "c.py", "b.py"]
    assert "not in MODEL_CALL_SITES" in problems[0]
    assert "Remove the entry" in problems[1]
    assert "calls=2" in problems[2] and "finds 3" in problems[2]


def _scopes_opened(path: Path) -> set[tuple[str, str]]:
    """`(site, kind)` of every `model_call_scope("site", CallKind.KIND)` the file opens."""
    opened: set[tuple[str, str]] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "model_call_scope"):
            continue
        site, kind = [*node.args, None, None][:2]
        if isinstance(site, ast.Constant) and isinstance(kind, ast.Attribute):
            opened.add((str(site.value), kind.attr))
    return opened


def test_every_scoped_site_is_in_scoped_sites_and_opens_its_scope() -> None:
    """A path and a count say nothing of the class: a chat call recorded as SCOPED must be one that really opens the
    scope the label reads."""
    scoped = {path for path, site in MODEL_CALL_SITES.items() if site.cls is SiteClass.SCOPED}
    assert scoped <= SCOPED_SITES.keys(), f"SCOPED in MODEL_CALL_SITES, missing from SCOPED_SITES: {scoped - SCOPED_SITES.keys()}"
    for path, entry in SCOPED_SITES.items():
        assert (entry.site, entry.kind.name) in _scopes_opened(ROOT / path), (
            f"{path} opens no model_call_scope({entry.site!r}, CallKind.{entry.kind.name})"
        )
