"""Linear label groups on real Neo4j, ArangoDB and PostgreSQL: the whole sync stores each issue's group values, and an outage of the
label listing leaves them unknown rather than absent. Linear's servers are the fake of ``linear_workspace``.

Environment: as ``test_linear_access_real_backends``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.models import entities
from app.modules.attributes.claims import SOURCE_ATTRIBUTES, decode_map
from app.modules.attributes.coverage import INDEXED, CoverageStore
from app.modules.attributes.values_pass import chunk_is_current
from app.services.graph_db import attr_rev
from tests.integration.graph_db.test_linear_access_real_backends import (
    _Env,
    _people,
    env,  # noqa: F401 — fixture
)
from tests.support.in_memory_config import InMemoryConfigService

PROPERTY = "/issue:"
BREACHES = 1_788_393_600_000  # 2026-09-03T00:00:00Z

if TYPE_CHECKING:
    from tests.integration.graph_db.linear_workspace import Issue

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture(autouse=True)
def _claims_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.LINEAR}))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)


async def _prepare(env: _Env) -> InMemoryConfigService:  # noqa: F811
    if hasattr(env.graph, "http_client"):
        await env.graph.http_client.ensure_computed_values(
            CollectionNames.RECORDS.value, attr_rev.ATTR_REV_COMPUTED_VALUES)
    connector = await env._connector()
    base, config = connector.config_service, InMemoryConfigService()
    real_get = config.get_config

    async def get_config(path: str, default: object = None, **kwargs: object) -> object:
        return base.config if path == base.path else await real_get(path, default, **kwargs)

    config.get_config = get_config
    connector.config_service = config
    return config


async def _values(env: _Env, issue: Issue) -> dict[str, Any] | None:  # noqa: F811
    """The stored label group values, None while they are unknown."""
    stored = await _stored(env, issue)
    return None if stored is None else {k: v for k, v in stored.items() if PROPERTY not in k}


async def _properties(env: _Env, issue: Issue) -> dict[str, Any] | None:  # noqa: F811
    """The stored issue property values by field id, None while they are unknown."""
    stored = await _stored(env, issue)
    return None if stored is None else {k.split(PROPERTY)[1]: v for k, v in stored.items() if PROPERTY in k}


async def _stored(env: _Env, issue: Issue) -> dict[str, Any] | None:  # noqa: F811
    record = await env.record(issue.id)
    assert record is not None
    return decode_map(record, SOURCE_ATTRIBUTES) if chunk_is_current(record, 1) else None


async def test_a_sync_stores_values_and_an_outage_leaves_them_unknown_until_the_next(env: _Env) -> None:  # noqa: F811
    p = await _people(env, "alice")
    ws = env.ws
    team = ws.team("ENG", members=[p["sync"], p["alice"]])
    severity = ws.label("Severity", is_group=True)
    s1, s2, plain = ws.label("S1", group=severity), ws.label("S2", group=severity), ws.label("Plain")
    issue, bare = ws.issue(team, "Login fails"), ws.issue(team, "No labels")
    issue.labels = [s1, plain]
    config = await _prepare(env)
    key = f"{env.connector_id}/labelgroup:{severity.id}"

    bare.sla_breaches_at = BREACHES
    await env.sync()
    assert await _values(env, issue) == {key: [s1.id]}
    assert await _values(env, bare) == {}
    # The issue properties are stored beside the groups, from the same listing.
    assert await _properties(env, issue) == {"state_type": "unstarted"}
    assert await _properties(env, bare) == {"state_type": "unstarted", "sla_breaches_at": "2026-09-03T00:00:00.000Z"}
    assert (await CoverageStore(config).load(env.org_id, env.connector_id))[
        f"{env.connector_id}/issue:sla_breaches_at"] == INDEXED
    assert (await CoverageStore(config).load(env.org_id, env.connector_id))[key] == INDEXED

    ws.failing["issuelabels"] = lambda _: True
    issue.labels, issue.updated_at = [s2], ws.tick()
    await env.sync()
    assert await _values(env, issue) is None
    assert await _values(env, bare) == {}

    del ws.failing["issuelabels"]
    await env.sync()
    assert await _values(env, issue) == {key: [s2.id]}
