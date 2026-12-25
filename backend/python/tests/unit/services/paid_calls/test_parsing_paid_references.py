"""No reference to a paid entry point in the pod's import closure outside the site registry or the baseline.

The baseline (``parsing_paid_references_baseline.json``) holds today's legacy references: code that stays in the pod until
Removing ``InProcessPaidCalls`` (the VLM page reader, the Azure DI client, the model factory itself) and code of other
services that the pod's image carries but never runs (the baseline names it so a new reference there is still a decision). It
only shrinks. When it is empty, a pod can make the runtime tripwire unconditional.

This replaces the old import ratchet, which scanned three directories for ``from ... import`` lines and passed all six of the
planted bypasses. Each of them is a negative control below.
"""

from __future__ import annotations

import functools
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

# The first test to need the scan waits for all of it, over the default minute on a slow runner. Stopped there it is not
# cached, so each later test started it again and the shard ran into its job limit.
pytestmark = pytest.mark.timeout(300)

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


_scan_the_closure = scan_closure


@functools.cache
def _real_scan() -> tuple[Reference, ...]:
    """The scan of the real closure takes seconds, and no test here changes the tree it reads: it runs once."""
    return tuple(_scan_the_closure())


@pytest.fixture(autouse=True)
def _scan_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(f"{__name__}.scan_closure", lambda: list(_real_scan()))


def _allowed(ref: Reference, scopes: set[str], site_modules: set[str]) -> bool:
    if ref.where in scopes:
        return True
    # A module that holds a registered site imports the paid names its sites call. Only the import is exempt: a call
    # or any other reference at module level runs outside every site.
    return ref.is_import and ref.scope == MODULE_LEVEL and ref.module in site_modules


#: A baseline entry for an import statement: ``import <name>``. An import runs nothing, so a module allowed to import a
#: paid name is not thereby allowed to call it there; the two kinds are separate entries.
IMPORT_PREFIX = "import "


def entry(ref: Reference) -> str:
    return f"{IMPORT_PREFIX}{ref.name}" if ref.is_import else ref.name


def outside_registry() -> dict[str, list[str]]:
    scopes = site_scopes()
    site_modules = {scope.split(":")[0] for scope in scopes}
    found: dict[str, set[str]] = {}
    for ref in scan_closure():
        if not _allowed(ref, scopes, site_modules):
            found.setdefault(ref.where, set()).add(entry(ref))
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


def new_references() -> dict[str, list[str]]:
    known = baseline()
    current = outside_registry()
    return {where: sorted(set(names) - set(known.get(where, []))) for where, names in current.items()
            if set(names) - set(known.get(where, []))}


def test_no_reference_to_a_paid_entry_point_gains_a_place_in_the_closure() -> None:
    added = new_references()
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
    planted = references(PLANTED["module alias"], "app.utils.converters.docling_doc_to_blocks")

    monkeypatch.setattr(f"{__name__}.scan_closure", lambda: [*_real_scan(), *planted])
    assert "app.utils.converters.docling_doc_to_blocks:f" in outside_registry()
    assert "app.utils.converters.docling_doc_to_blocks:f" not in baseline()


def test_site_functions_and_support_are_the_only_registered_scopes() -> None:
    scopes = site_scopes()
    assert "app.utils.table_enrichment:first_site" in scopes and "app.utils.table_enrichment:rows_site" in scopes
    assert "app.utils.table_enrichment:summary_headers_site" in scopes
    assert "app.services.paid_calls.table_sites:csv_header_detection" in scopes
    assert not any(":_call_llm" in scope for scope in scopes)


def test_a_use_of_an_aliased_paid_name_inside_a_site_module_is_that_functions_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    """A site module may import paid names at module level (its sites call them). An alias of one (``as g``, or ``g =``)
    used in a function outside the registry is that function's reference, and fails the registry check."""
    module = "app.utils.table_enrichment"
    for source in (
        "from app.services.llm_gateway.gateway import get_llm_gateway as g\ndef not_a_site():\n    return g()\n",
        "from app.services.llm_gateway.gateway import get_llm_gateway\ng = get_llm_gateway\ndef not_a_site():\n    return g()\n",
    ):
        planted = references(source, module)
        assert Reference(module, "not_a_site", "get_llm_gateway") in planted, source
        monkeypatch.setattr(f"{__name__}.scan_closure", lambda planted=planted: [*_real_scan(), *planted])
        assert f"{module}:not_a_site" in outside_registry(), source


def test_a_helper_loaded_by_a_literal_dynamic_import_is_in_the_closure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``importlib.import_module("app.x")`` and ``__import__("app.x")`` bring ``app.x`` into the closure, so a paid call in
    that helper is scanned."""
    from tests.unit.services.paid_calls import paid_references as pr

    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("")
    (tmp_path / "app" / "entry.py").write_text(
        "import importlib\ndef load():\n    importlib.import_module('app.planted')\n    __import__('app.other')\n",
    )
    (tmp_path / "app" / "planted.py").write_text("from app.utils import llm\nasync def f(c):\n    return await llm.get_llm_for_role(c, 'x')\n")
    (tmp_path / "app" / "other.py").write_text("")
    monkeypatch.setattr(pr, "BACKEND", tmp_path)
    modules = pr.closure(("app.entry",))
    assert {"app.planted", "app.other"} <= set(modules)
    assert any(ref.where == "app.planted:f" for ref in pr.scan_closure(("app.entry",)))


@pytest.mark.parametrize("source", [
    "from app.services.llm_gateway.gateway import get_llm_gateway\nGATEWAY = get_llm_gateway()\n",
    "from app.services.llm_gateway import gateway\nGATEWAY = gateway.get_llm_gateway()\n",
    "import app.services.llm_gateway.gateway as gw\nGATEWAY = getattr(gw, 'get_llm_gateway')()\n",
])
def test_a_module_level_call_in_a_site_module_fails_the_registry_check(source: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The site module's import of a paid name is exempt; a module-level call of it is not, though it is scoped to
    ``<module>`` like the import."""
    module = "app.utils.table_enrichment"
    planted = references(source, module)
    assert any(not ref.is_import and ref.scope == MODULE_LEVEL for ref in planted), source
    monkeypatch.setattr(f"{__name__}.scan_closure", lambda: [*_real_scan(), *planted])
    assert f"{module}:{MODULE_LEVEL}" in outside_registry(), source


def test_a_site_modules_import_of_a_paid_name_stays_exempt(monkeypatch: pytest.MonkeyPatch) -> None:
    module = "app.utils.table_enrichment"
    planted = references("from app.services.llm_gateway.gateway import get_llm_gateway\n", module)
    assert planted and all(ref.is_import for ref in planted)
    monkeypatch.setattr(f"{__name__}.scan_closure", lambda: [*_real_scan(), *planted])
    assert f"{module}:{MODULE_LEVEL}" not in outside_registry()


SITE_MODULE = "app.utils.table_enrichment"
_GATEWAY_IMPORT = "from app.services.llm_gateway.gateway import get_llm_gateway\n"


@pytest.mark.parametrize("source", [
    _GATEWAY_IMPORT + "def first_site(gateway=get_llm_gateway()):\n    return gateway\n",
    _GATEWAY_IMPORT + "async def first_site(*, gateway=get_llm_gateway()):\n    return gateway\n",
    _GATEWAY_IMPORT + "@get_llm_gateway\ndef first_site():\n    return None\n",
    _GATEWAY_IMPORT + "def first_site(gateway: get_llm_gateway() = None):\n    return gateway\n",
])
def test_a_default_or_decorator_of_a_registered_site_runs_outside_it(source: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defaults, decorators and annotations run when the ``def`` runs, at import, not when the site is called: they are
    the module's references, not the registered site's."""
    planted = references(source, SITE_MODULE)
    assert not any(ref.where == f"{SITE_MODULE}:first_site" for ref in planted), source
    assert any(not ref.is_import and ref.scope == MODULE_LEVEL for ref in planted), source
    monkeypatch.setattr(f"{__name__}.scan_closure", lambda: [*_real_scan(), *planted])
    assert f"{SITE_MODULE}:{MODULE_LEVEL}" in outside_registry(), source


def test_a_call_in_the_body_of_a_registered_site_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The control for the test above: the same call, moved into the body, is the site's."""
    planted = references(_GATEWAY_IMPORT + "def first_site(gateway=None):\n    return get_llm_gateway()\n", SITE_MODULE)
    assert Reference(SITE_MODULE, "first_site", "get_llm_gateway") in planted
    monkeypatch.setattr(f"{__name__}.scan_closure", lambda: [*_real_scan(), *planted])
    assert f"{SITE_MODULE}:first_site" not in outside_registry()
    assert f"{SITE_MODULE}:{MODULE_LEVEL}" not in outside_registry()


def test_a_module_level_call_beside_a_baselined_import_is_new(monkeypatch: pytest.MonkeyPatch) -> None:
    """A module on the baseline for importing a paid name gains a module-level call of it: that call is a new reference,
    though the module and the name are both on the baseline."""
    module = "app.modules.named_entities.strategies.agent.transport"
    where = f"{module}:{MODULE_LEVEL}"
    assert baseline()[where] == [f"{IMPORT_PREFIX}get_llm_gateway"], "the module is baselined for its import only"
    planted = references(_GATEWAY_IMPORT + "GATEWAY = get_llm_gateway()\n", module)
    monkeypatch.setattr(f"{__name__}.scan_closure", lambda: [*_real_scan(), *planted])
    assert new_references() == {where: ["get_llm_gateway"]}
