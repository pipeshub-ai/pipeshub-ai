"""The model call inventory (`MODEL_CALL_SITES`) matches the model calls in the code.

A call site the inventory does not record escapes it: nobody decided how that call relates to an answer's label.
"""

from __future__ import annotations

from pathlib import Path

from app.modules.agents.privacy import inventory
from app.modules.agents.privacy.inventory import MODEL_CALL_SITES, scan_model_calls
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
