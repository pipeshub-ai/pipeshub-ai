"""A test marked ``arango_only`` is collected on the ArangoDB leg alone, and one marked ``neo4j_only`` on the Neo4j leg.

The backend-matrix and pg-runtime jobs fail on any skip, because a skip is a test that did not run against the
backend. A test that cannot apply to a store is left out of its collection instead.

``neo4j_env`` and ``arango_env`` read the backends' connection settings (``_backends.py``).
"""

from __future__ import annotations

import pytest

from app.config import custom_source_stores
from app.modules.retrieval import people_lookup

from ._backends import ArangoEnv, Neo4jEnv, arango_env, neo4j_env

#: What a test marked for one store is left out of: the fixture params that name another one.
_OTHER_STORES = {
    "arango_only": {"neo4j", "postgres", "postgres_kg", "postgres_served"},
    "neo4j_only": {"arango", "postgres", "postgres_kg", "postgres_served"},
}


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    left_out = {
        item for item in items if getattr(item, "callspec", None) is not None
        for marker, others in _OTHER_STORES.items()
        if item.get_closest_marker(marker) and any(isinstance(v, str) and v in others for v in item.callspec.params.values())
    }
    if left_out:
        config.hook.pytest_deselected(items=list(left_out))
        items[:] = [item for item in items if item not in left_out]


#: Suites that build sparse, synthetic worlds to exercise access, closure and projection logic, not payloads the
#: application writes: graph schema validation is off for them. Every other suite here (the real-writer ones:
#: KB pushes, partial-write failures, record-write concurrency, entity and connector writes, ...) stays strict.
_SYNTHETIC_WORLD_MODULES = frozenset({
    "test_conformance", "test_kg_capture", "test_kg_closure_parity", "test_kg_derivation", "test_kg_guard",
    "test_kg_projection", "test_kg_projection_races", "test_kg_sql_helpers", "test_access", "test_identity",
    "test_core", "test_linear_access_real_backends",
})


@pytest.fixture(autouse=True)
def _synthetic_worlds_skip_schema_validation(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.module.__name__.rsplit(".", 1)[-1] in _SYNTHETIC_WORLD_MODULES:
        monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")


@pytest.fixture(autouse=True)
def _people_lookup_deadline_for_real_stores(monkeypatch: pytest.MonkeyPatch) -> None:
    """These suites check who a people lookup lists, not how fast. On a shared CI runner the first reads of a fresh
    store can pass the lookup's 3 s deadline, which answers 503 (PeopleLookupUndecided) and fails a test about
    something else. The deadline itself is checked in tests/unit/api/routes/test_search_people.py and test_search_people_recent.py."""
    monkeypatch.setattr(people_lookup, "DEADLINE_SECONDS", 30.0)


#: The graph stores custom sources are offered on, as released.
RELEASED_STORES = custom_source_stores.STORES


@pytest.fixture(autouse=True)
def _custom_sources_on_every_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests of custom sources run on ArangoDB too, where a release refuses them. No installation can do this: see
    tests/unit/connectors/sources/custom_source/test_not_offered.py; the refusal is in test_custom_source_not_offered.py."""
    monkeypatch.setattr(custom_source_stores, "STORES", RELEASED_STORES | {"arangodb"})


@pytest.fixture(scope="session", name="neo4j_env")
def _neo4j_env_fixture() -> Neo4jEnv:
    return neo4j_env()


@pytest.fixture(scope="session", name="arango_env")
def _arango_env_fixture() -> ArangoEnv:
    return arango_env()
