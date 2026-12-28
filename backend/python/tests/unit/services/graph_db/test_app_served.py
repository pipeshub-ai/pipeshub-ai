"""The gate's app test (``app_visibility``): which off connectors keep serving their records, and that every store's gate uses it."""
from __future__ import annotations

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.app_visibility import (
    ADMIN_OFF_AT,
    CONFIG_SAVE_GRACE_MS,
    CONFIG_SAVE_OFF_AT,
    CREDENTIALS_REVOKED_AT,
    RECORDS_WHEN_OFF,
    REVOKED_GRACE_MS,
    aql_app_served,
    cypher_app_served,
    is_app_served,
    records_when_off,
    sql_app_served,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.permissions import _GATE_SQL

NOW = 1_800_000_000_000


@pytest.mark.parametrize(("app", "served"), [
    ({}, True),                                                                         # on, made before the setting
    ({"isActive": False, "isAuthenticated": False}, True),                              # a config save's off: no marker
    ({RECORDS_WHEN_OFF: "hide", "isActive": False, "isAuthenticated": False}, True),
    ({RECORDS_WHEN_OFF: "hide", ADMIN_OFF_AT: NOW}, False),
    ({RECORDS_WHEN_OFF: "keep", ADMIN_OFF_AT: NOW}, True),
    ({ADMIN_OFF_AT: NOW}, True),                                                        # existing connector: keep
    ({RECORDS_WHEN_OFF: "hide", CREDENTIALS_REVOKED_AT: NOW - REVOKED_GRACE_MS + 1}, True),
    ({RECORDS_WHEN_OFF: "hide", CREDENTIALS_REVOKED_AT: NOW - REVOKED_GRACE_MS}, False),  # the edge: 24 h exactly hides
    ({RECORDS_WHEN_OFF: "keep", CREDENTIALS_REVOKED_AT: NOW - 2 * REVOKED_GRACE_MS}, True),
    ({RECORDS_WHEN_OFF: "HIDE", ADMIN_OFF_AT: NOW}, False),                              # unknown setting: hide
    ({RECORDS_WHEN_OFF: 1, ADMIN_OFF_AT: NOW}, False),
    ({RECORDS_WHEN_OFF: "hide", ADMIN_OFF_AT: "yesterday"}, False),                     # any marker hides
    ({RECORDS_WHEN_OFF: "hide", CREDENTIALS_REVOKED_AT: "soon"}, False),                # a time that is not a number hides
    ({RECORDS_WHEN_OFF: "hide", CREDENTIALS_REVOKED_AT: True}, False),
    ({"status": "DELETING"}, False),
    ({RECORDS_WHEN_OFF: "keep", "status": "DELETING"}, False),
    # An off for a configuration save keeps serving while the save may still come, then is an off like any other.
    ({RECORDS_WHEN_OFF: "hide", CONFIG_SAVE_OFF_AT: NOW - CONFIG_SAVE_GRACE_MS + 1}, True),
    ({RECORDS_WHEN_OFF: "hide", CONFIG_SAVE_OFF_AT: NOW - CONFIG_SAVE_GRACE_MS}, False),
    ({RECORDS_WHEN_OFF: "keep", CONFIG_SAVE_OFF_AT: NOW - 2 * CONFIG_SAVE_GRACE_MS}, True),
    ({CONFIG_SAVE_OFF_AT: NOW - 2 * CONFIG_SAVE_GRACE_MS}, True),                       # existing connector: keep
    ({RECORDS_WHEN_OFF: "hide", CONFIG_SAVE_OFF_AT: "soon"}, False),
    ({RECORDS_WHEN_OFF: "hide", CONFIG_SAVE_OFF_AT: NOW, ADMIN_OFF_AT: NOW}, False),     # an admin's off hides at once
])
def test_which_apps_are_served(app: dict, served: bool) -> None:
    assert is_app_served(app, now_ms=NOW) is served


def test_a_configuration_save_keeps_records_readable_for_thirty_minutes() -> None:
    """Long enough for an admin to finish a save; short enough that an abandoned one does not keep records readable past it."""
    assert CONFIG_SAVE_GRACE_MS == 30 * 60 * 1000


def test_an_app_that_could_not_be_read_is_not_served() -> None:
    assert is_app_served(None) is False


@pytest.mark.parametrize(("value", "read"), [(None, "keep"), ("keep", "keep"), ("hide", "hide"), ("Keep", "hide"), ("", "hide"), (0, "hide")])
def test_the_setting_reads_absent_as_keep_and_anything_unknown_as_hide(value: object, read: str) -> None:
    assert records_when_off({} if value is None else {RECORDS_WHEN_OFF: value}) == read


def test_every_arm_of_every_gate_tests_the_served_clause() -> None:
    cypher = Neo4jProvider._kh_gate_cypher()
    for var in ("gatedApp", "kh_linkedApp", "kh_limitedApp"):
        assert cypher_app_served(var) in cypher
    aql = ArangoHTTPProvider._kh_gate_aql()
    for var in ("linked", "kh_lim", "gated"):
        assert aql_app_served(var) in aql
    gated = _GATE_SQL[_GATE_SQL.index("ga AS MATERIALIZED"):_GATE_SQL.index("SELECT 'grantee'")]
    assert sql_app_served("a") in gated


def test_entity_search_lists_only_served_apps_on_every_store() -> None:
    """Entity search builds its own app list (bounded candidate passes per app); a hidden connector there would take the
    slots of a served one. Each store's list applies the served clause (behaviour: the twin's ``entity_search_apps``)."""
    import inspect

    from app.services.graph_db.postgres.entity_access import EntityAccessMixin

    assert 'cypher_app_served("app")' in inspect.getsource(Neo4jProvider.get_entity_access_context)
    assert 'aql_app_served("app")' in inspect.getsource(ArangoHTTPProvider.get_entity_access_context)
    assert 'sql_app_served("a")' in inspect.getsource(EntityAccessMixin.get_entity_access_context)
