"""Jira Cloud records the coverage of every custom field it registers, not only of the ones its issue search asks for."""

from __future__ import annotations

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.sources.atlassian.jira import custom_attributes as ca
from app.models import entities
from app.modules.attributes import coverage as cov
from app.services.graph_db import attr_rev
from tests.unit.connectors.sources.test_jira_cloud_connector import _make_mock_response
from tests.unit.connectors.sources.test_jira_cloud_custom_attributes import _connector

_CT = "com.atlassian.jira.plugin.system.customfieldtypes:"
SITE = [{"id": f"customfield_{n}", "name": f"Field {n}", "custom": True, "schema": {"type": "number", "custom": _CT + "float"}}
        for n in range(10_000, 10_000 + ca.MAX_FETCHED_ATTRIBUTES + 2)]


class _Project:
    external_group_id = "P1"


@pytest.mark.asyncio
async def test_a_field_past_the_fetched_window_reads_building_never_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.JIRA}))
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    connector = _connector(_make_mock_response(200, SITE))
    await connector._load_attribute_fields()
    assert len(connector._attribute_fields) == ca.MAX_FETCHED_ATTRIBUTES

    await connector._record_attribute_coverage([(_Project(), None)],
                                               {"full_sync_project_ids": {"P1"}, "failed_project_keys": []})
    stored = await cov.CoverageStore(connector.config_service).load("org-cov-1", "conn-jira-cov")
    assert len(stored) == len(SITE)
    assert stored["conn-jira-cov/customfield_10000"] == cov.INDEXED
    # Not asked for by this sync, so never read: a filter on it answers "still building", not "no such attribute".
    assert stored[f"conn-jira-cov/customfield_{10_000 + len(SITE) - 1}"] == cov.BUILDING
