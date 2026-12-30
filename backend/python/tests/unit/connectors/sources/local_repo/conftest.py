"""Process-wide caches of the repository store, restored after each test.

The store keeps per-process registries (the schema-preparation cache of each database file, the calls parked for the next build, the re-derivation
marks). Several tests clear or fill them to stand for "a process that has not opened this database yet"; without a restore the entries they remove or
add are another test's state in the same worker, which makes a test depend on the order of the files run (the suite must not).
"""

from __future__ import annotations

import sys

import pytest

from app.connectors.sources.local_repo import manifest_db, store

_NAMES = ("_PREPARED", "_orphans", "_derived", "_e1_checked")


def _registries() -> list[tuple[object, str, dict]]:
    found = []
    modules = [manifest_db, store, *(m for name, m in list(sys.modules.items()) if name.startswith("tests.support.") and m is not None)]
    for module in modules:
        for name in _NAMES:
            registry = getattr(module, name, None)
            if isinstance(registry, dict):
                found.append((module, name, registry))
    return found


@pytest.fixture(autouse=True)
def restore_store_registries():  # noqa: ANN201
    saved = [(registry, dict(registry)) for _, _, registry in _registries()]
    yield
    for registry, before in saved:
        registry.clear()
        registry.update(before)
