import pytest


@pytest.fixture(autouse=True)
def _a_store_they_are_offered_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset, the variable names ArangoDB, where custom sources are not offered: ``test_not_offered.py``."""
    monkeypatch.setenv("DATA_STORE", "neo4j")
