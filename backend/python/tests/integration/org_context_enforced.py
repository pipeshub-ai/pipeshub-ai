"""Autouse fixture for the suites that run the services' own entry points: enforce mode, and no org-context violation at all."""

from collections.abc import Iterator

import pytest

from app import platform_events


@pytest.fixture(autouse=True)
def enforced_org_context(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Enforce (the default) refuses an access with no org or another org's; the announced violation also catches one
    whose refusal the code swallowed, which a passing test would otherwise hide. Recorded whatever listens to it, so it
    holds with telemetry on or off."""
    monkeypatch.delenv("ORG_CONTEXT_MODE", raising=False)
    seen: list[tuple[object, object]] = []
    stop = platform_events.on("org_context.violated", lambda _name, payload: seen.append((payload.get("kind"), payload.get("site"))))
    try:
        yield
    finally:
        stop()
    assert seen == [], f"an org-scoped access ran with no org or another org's: {seen}"
