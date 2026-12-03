"""The architecture guard of the cleanup rules: a rule lives once, in shared code, as a non-abstract interface default on
the generic primitives, and no provider overrides it unless the override is listed with its reason and the contract
scenario it passes (``graph_provider_classes.SHARED_DEFAULTS`` and ``ALLOWED_OVERRIDES``)."""

from __future__ import annotations

import inspect

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

# At the top, not skipped: a provider that fails to import must fail this guard, not skip it for every backend.
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.cleanup_contract.scenarios import SCENARIOS
from tests.unit.connectors.graph_provider_classes import (
    ALLOWED_OVERRIDES,
    SHARED_DEFAULTS,
    shared_rule_overrides,
)

PROVIDERS: list[type] = [ArangoHTTPProvider, Neo4jProvider, PostgresGraphProvider]


def _delegates_to_common(name: str) -> bool:
    return "app.services.graph_db.common." in inspect.getsource(getattr(IGraphDBProvider, name))


def test_every_shared_default_is_a_body_of_the_interface() -> None:
    for name in sorted(SHARED_DEFAULTS):
        method = getattr(IGraphDBProvider, name)
        assert not getattr(method, "__isabstractmethod__", False), f"{name} is abstract"
        assert "raise NotImplementedError" not in inspect.getsource(method), f"{name} has no shared body"


def test_every_interface_method_on_a_common_rule_is_listed() -> None:
    on_common = {n for n, fn in inspect.getmembers(IGraphDBProvider, inspect.isfunction)
                 if not n.startswith("_") and _delegates_to_common(n)}
    assert on_common - SHARED_DEFAULTS == set(), "list these in graph_provider_classes.SHARED_DEFAULTS"


def test_no_provider_overrides_a_shared_default_unless_listed() -> None:
    overrides = shared_rule_overrides(PROVIDERS)
    assert overrides - ALLOWED_OVERRIDES.keys() == set(), (
        "a shared cleanup rule is overridden: remove the override, or list it in ALLOWED_OVERRIDES with the measured reason")
    assert ALLOWED_OVERRIDES.keys() - overrides == set(), "ALLOWED_OVERRIDES lists an override that no longer exists"


def test_every_allowed_override_names_its_reason_and_a_contract_scenario() -> None:
    names = {s.name for s in SCENARIOS}
    for key, (reason, scenario) in ALLOWED_OVERRIDES.items():
        assert reason.strip(), key
        assert scenario in names, f"{key}: no contract scenario {scenario!r}"


def test_the_guard_sees_an_override_in_a_mixin_and_keys_it_by_the_class_that_defines_it() -> None:
    class Mixin:
        async def delete_orphan_nodes(self, *a: object, **k: object) -> None: ...

    class Sub(Mixin, ArangoHTTPProvider):
        pass

    # Same name as the listed class, elsewhere: the listed override does not cover it.
    namesake = type("PostgresGraphProvider", (PostgresGraphProvider,), {"count_org_nodes": lambda self, org_id: 0})

    found = shared_rule_overrides([Sub, namesake])
    assert (f"{Mixin.__module__}.{Mixin.__qualname__}", "delete_orphan_nodes") in found
    assert (f"{namesake.__module__}.{namesake.__qualname__}", "count_org_nodes") in found
    assert {k for k in found if k[1] == "count_org_nodes"} - ALLOWED_OVERRIDES.keys(), "a namesake's override passed as the listed one"
