"""No reference to a paid entry point in the pod's import closure outside the site registry or the baseline.

The baseline (``parsing_paid_references_baseline.json``) holds today's legacy references: code that stays in the pod until
Removing ``InProcessPaidCalls`` (the VLM page reader, the Azure DI client, the model factory itself) and code of other
services that the pod's image carries but never runs (the baseline names it so a new reference there is still a decision). It
only shrinks. When it is empty, a pod can make the runtime tripwire unconditional.

This replaces the old import ratchet, which scanned three directories for ``from ... import`` lines and passed all six of the
planted bypasses. Each of them is a negative control below.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.paid_calls.table_sites import site_scopes
from tests.unit.services.paid_calls.paid_references import (
    MODULE_LEVEL,
    Reference,
    closure,
    references,
    scan_closure,
)

BASELINE = Path(__file__).with_name("parsing_paid_references_baseline.json")
#: A build that carries more code in the pod's import closure keeps that code's references in a file of its own beside this
#: one (the same shape); the file is absent from a build without such code.
OVERLAY = Path(__file__).with_name("parsing_paid_references_baseline_overlay.json")


def baseline() -> dict[str, list[str]]:
    merged: dict[str, set[str]] = {}
    for path in (BASELINE, OVERLAY):
        if path.exists():
            for where, names in json.loads(path.read_text()).items():
                merged.setdefault(where, set()).update(names)
    return {where: sorted(names) for where, names in merged.items()}


def _allowed(ref: Reference, scopes: set[str], site_modules: set[str]) -> bool:
    if ref.where in scopes:
        return True
    # A module that holds a registered site imports the paid names its sites call at module level.
    return ref.scope == MODULE_LEVEL and ref.module in site_modules


def outside_registry() -> dict[str, list[str]]:
    scopes = site_scopes()
    site_modules = {scope.split(":")[0] for scope in scopes}
    found: dict[str, set[str]] = {}
    for ref in scan_closure():
        if not _allowed(ref, scopes, site_modules):
            found.setdefault(ref.where, set()).add(ref.name)
    return {where: sorted(names) for where, names in sorted(found.items())}


def test_the_closure_reaches_the_modules_that_held_the_bypasses() -> None:
    """The old scan never saw the table library or the converters; the closure must."""
    modules = closure()
    for module in (
        "app.utils.table_enrichment", "app.utils.converters.docling_doc_to_blocks", "app.modules.parsers.csv.csv_parser",
        "app.modules.parsers.excel.excel_parser", "app.modules.parsers.pdf.vlm_ocr_strategy",
        "app.modules.parsers.blocks.blocks_parser",
    ):
        assert module in modules, module


def test_no_reference_to_a_paid_entry_point_gains_a_place_in_the_closure() -> None:
    known = baseline()
    current = outside_registry()
    added = {where: sorted(set(names) - set(known.get(where, []))) for where, names in current.items()
             if set(names) - set(known.get(where, []))}
    assert not added, f"new references to paid entry points (route them through PaidCalls, or register the site): {added}"


def test_the_baseline_only_shrinks() -> None:
    known = baseline()
    current = outside_registry()
    stale = {where: sorted(set(names) - set(current.get(where, []))) for where, names in known.items()
             if set(names) - set(current.get(where, []))}
    assert not stale, f"remove these from {BASELINE.name} or {OVERLAY.name} (the references are gone): {stale}"


# --- negative controls: six bypasses, each of which the old import ratchet passed -------------------------

PLANTED = {
    "module alias": "import app.utils.llm as llm\nasync def f(c):\n    return await llm.get_llm_for_role(c, 'indexing')\n",
    "attribute on an imported module": "from app.utils import llm\nasync def f(c):\n    return await llm.get_llm_for_role(c, 'x')\n",
    "from-import of the gateway": "from app.services.llm_gateway.gateway import get_llm_gateway as g\ndef f():\n    return g()\n",
    "importlib": "import importlib\ndef f():\n    return importlib.import_module('app.modules.ocr.vlm')\n",
    "getattr by name": "def f(module):\n    return getattr(module, 'cached_model_call')\n",
    "the structured-call helper": "from app.utils.streaming import invoke_with_structured_output_and_reflection\n",
    "the azure sdk": "from azure.ai.documentintelligence.aio import DocumentIntelligenceClient\n",
}


@pytest.mark.parametrize("label", list(PLANTED))
def test_a_planted_bypass_is_found(label: str) -> None:
    assert references(PLANTED[label], "app.utils.planted"), label


def test_a_planted_bypass_in_a_closure_module_fails_the_registry_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """The planted reference sits in a module of the closure that is on no baseline, so it is outside the registry."""
    real = scan_closure
    planted = references(PLANTED["module alias"], "app.utils.converters.docling_doc_to_blocks")

    monkeypatch.setattr(f"{__name__}.scan_closure", lambda: [*real(), *planted])
    assert "app.utils.converters.docling_doc_to_blocks:f" in outside_registry()
    assert "app.utils.converters.docling_doc_to_blocks:f" not in baseline()


def test_site_functions_and_support_are_the_only_registered_scopes() -> None:
    scopes = site_scopes()
    assert "app.utils.table_enrichment:first_site" in scopes and "app.utils.table_enrichment:rows_site" in scopes
    assert "app.utils.table_enrichment:summary_headers_site" in scopes
    assert "app.services.paid_calls.table_sites:csv_header_detection" in scopes
    assert not any(":_call_llm" in scope for scope in scopes)
