"""The integration suites' violation check works whether or not the telemetry plug-in listens."""

import pytest

from app.core import org_context
from tests.integration import (
    org_context_enforced,  # the module, not the name: an imported autouse fixture would run here
)


def _fixture_body(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN202
    return org_context_enforced.enforced_org_context.__wrapped__(monkeypatch)


def test_an_announced_violation_fails_the_test(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _fixture_body(monkeypatch)
    next(body)
    monkeypatch.setenv("ORG_CONTEXT_MODE", "shadow")     # a refusal the code swallowed: counted, let through
    org_context.ambient_org("org_x", site="fixture-check")
    with pytest.raises(AssertionError, match="no org or another org"):
        next(body)


def test_no_violation_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _fixture_body(monkeypatch)
    next(body)
    with pytest.raises(StopIteration):
        next(body)
