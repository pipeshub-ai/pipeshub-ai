"""The scheduled-connector listing reads each connector's settings bound to that connector's org.

The listing is called with a service token that names no org. Each settings read is wrapped in
``connector_org_scope(org_id, job)``, which binds the connector's org for that read; with no org it binds nothing.
"""

from app.connectors.api.connector_resolvers import connector_org_scope
from app.core.org_context import bound_org_id, system


def test_a_read_is_bound_to_the_connectors_org() -> None:
    with system("connector_schedule_listing"):
        assert bound_org_id() is None
        with connector_org_scope("org-1", "connector_schedule_listing"):
            assert bound_org_id() == "org-1"
        assert bound_org_id() is None


def test_no_org_binds_nothing() -> None:
    with system("connector_schedule_listing"):
        with connector_org_scope(None, "connector_schedule_listing"):
            assert bound_org_id() is None
        with connector_org_scope("", "connector_schedule_listing"):
            assert bound_org_id() is None


def test_the_router_takes_the_scope_from_the_edition_config() -> None:
    import app.connectors.api.router as router
    from app.edition_config import connector_org_scope as configured

    assert router.connector_org_scope is configured is connector_org_scope
