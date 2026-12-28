from unittest.mock import AsyncMock

import pytest


@pytest.fixture(autouse=True)
def _provider_queries_without_a_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests call provider methods directly, with mocked clients and made-up org ids, and no request or job around them, so
    no org is bound. They check query shapes and results; the org binding of every provider method is checked by
    tests/unit/core/test_org_context.py and by the integration suites, which run in enforce mode (the default)."""
    # shortcut: shadow here, not a bound org per test; bind one per test if a provider unit test ever checks org binding itself
    monkeypatch.setenv("ORG_CONTEXT_MODE", "shadow")


@pytest.fixture
def arango_grant_locks_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """For a unit test of an ArangoDB grant writer's own statements: its grant lock (``_grant_write``, ``_app_lock_aql``) takes no
    statement and no transaction of its own, so the test's mocked client sees only the writer's statements. The lock itself is pinned by
    ``test_arango_grant_lock_taken_first.py`` and the real-store tests."""
    from app.services.graph_db.arango import arango_http_provider as module

    monkeypatch.setattr(module.ArangoHTTPProvider, "_app_lock_aql", staticmethod(lambda *_a, **_k: ("", {})))
    monkeypatch.setattr(module.ArangoHTTPProvider, "lock_grant_apps", AsyncMock())
    monkeypatch.setattr(module.ArangoHTTPProvider, "_in_grant_transaction", lambda _self, _writes, run, **_wait: run(None))
    monkeypatch.setattr(module, "_holder_targets", AsyncMock(return_value=[]))
