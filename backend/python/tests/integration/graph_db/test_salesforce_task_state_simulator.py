"""Salesforce tasks on the connectors simulator: open and done from ``IsClosed``, the default priority ``Normal`` as
MEDIUM and a status as the normalised value, each asked with a phrase, on Neo4j and PostgreSQL.

Needs a simulator whose task ``IsClosed`` follows its status and which answers the Tooling API query for restriction
rules (connectors-simulator#171, #173): ``rtest-remote.sh --stores neo4j,postgres --sim <ref> --sim-serve salesforce``."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest

from app.config.constants.arangodb import Connectors
from tests.integration.connector_sim.harness import Org, Router
from tests.integration.graph_db import test_joint_connector_simulator as joint
from tests.integration.graph_db.test_joint_connector_simulator import (  # noqa: F401 - the org fixture
    PHRASE,
    Sim,
    _ask_and_check,
    _by_external,
    org,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1200)]
joint.SERVED.setdefault("salesforce", "salesforce")

# The address guard resolves the name before the router sends it to the simulator, so it must resolve; nothing is
# sent to it.
SALESFORCE_HOST = "acme.my.salesforce.com"
TASKS = [  # key, Status, Priority, says the phrase
    ("t0", "Completed", "Normal", True), ("t1", "Completed", "High", False), ("t2", "Not Started", "Normal", True),
    ("t3", "In Progress", "Normal", False), ("t4", "Deferred", "High", True), ("t5", "Waiting on someone else", "Low", True),
]


def _scenario() -> dict[str, Any]:
    said, plain = f"Noted on the call: {PHRASE}.", "Nothing of note."
    return {
        "domain": "acme.com", "clock": "wall", "connector_user": "admin",
        "roles": [{"key": "ceo", "name": "CEO"}],
        "users": [{"key": "admin", "first": "admin", "last": "Integration", "role": "ceo", "view_all": True,
                   "modify_all": True}],
        "accounts": [{"key": "acme", "name": "Acme Corp", "owner": "admin"}],
        "cases": [{"key": "c0", "subject": "Pump", "owner": "admin", "account": "acme"}],
        "tasks": [{"key": key, "subject": f"Follow up {key}", "owner": "admin", "what": "c0",
                   "fields": {"Status": status, "Priority": priority, "Description": said if phrase else plain}}
                  for key, status, priority, phrase in TASKS],
    }


async def test_salesforce_task_state_priority_and_status_with_text(org: Org, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811 - the org fixture
    from app.connectors.sources.salesforce.connector import SalesforceConnector

    Router(monkeypatch, lambda h: (h or "").lower().endswith(".salesforce.com")).install()
    sim = Sim({"Host": SALESFORCE_HOST})
    await sim.call("DELETE", "/_sim/faults")
    loaded = await sim.call("PUT", "/_sim/salesforce/scenario", _scenario())
    oauth = loaded["oauth"]
    token = await sim.http.post("/services/oauth2/token", data={
        "grant_type": "refresh_token", "client_id": oauth["client_id"], "client_secret": oauth["client_secret"],
        "refresh_token": oauth["refresh_token"]}, headers={"Host": SALESFORCE_HOST})
    assert token.status_code == 200, token.text
    api = {"Authorization": f"Bearer {token.json()['access_token']}"}
    q = "SELECT Id, Status, Priority, IsClosed, Description FROM Task"
    served = (await sim.call("GET", f"/services/data/v59.0/query?q={quote(q)}", headers=api))["records"]
    assert len(served) == len(TASKS)
    await org.setup([("admin@acme.com", "admin")])

    connector = await org.add_connector(
        SalesforceConnector, Connectors.SALESFORCE.value, "Salesforce", auth={"oauthConfigId": "joint-sim"},
        credentials={"access_token": token.json()["access_token"], "refresh_token": oauth["refresh_token"]},
        created_by=f"user-{org.user_key['admin@acme.com']}", init=False)
    connector._fetch_oauth_config_by_id = AsyncMock(return_value={"config": {
        "instance_url": f"https://{SALESFORCE_HOST}", "clientId": oauth["client_id"],
        "clientSecret": oauth["client_secret"]}})
    assert await connector.init() is not False
    try:
        await org.full_sync(connector)
    finally:
        # A query the simulator does not model answers 501: name it, so the gap is not read as a connector fault.
        assert await sim.call("GET", "/_sim/salesforce/unmodeled") == []
    ids = _by_external([d for d in await org.records(connector.connector_id) if d.get("recordType") == "TASK"])
    assert {t["Id"] for t in served} <= set(ids), sorted(ids)
    await org.index(connector, kinds={"TASK"})
    apps, asker = [connector.connector_id], "admin@acme.com"

    def tasks(test: Any) -> tuple[set[str], set[str]]:  # noqa: ANN401
        rows = [t for t in served if test(t)]
        return {ids[t["Id"]] for t in rows}, {ids[t["Id"]] for t in rows if PHRASE in str(t["Description"])}

    done, done_said = tasks(lambda t: t["IsClosed"])
    assert len(done) == 2, served
    await _ask_and_check(org, asker, apps, [{"field": "record_type", "in": ["TASK"]},
                                            {"field": "state_category", "in": ["done"]}],
                         want=done, marked=done_said, label="done tasks")
    normal, normal_said = tasks(lambda t: t["Priority"] == "Normal")
    assert len(normal) == 3, served
    await _ask_and_check(org, asker, apps, [{"field": "record_type", "in": ["TASK"]},
                                            {"field": "priority", "in": ["MEDIUM"]}],
                         want=normal, marked=normal_said, label="tasks of the default priority")
    waiting, waiting_said = tasks(lambda t: t["Status"] == "Waiting on someone else")
    await _ask_and_check(org, asker, apps, [{"field": "record_type", "in": ["TASK"]},
                                            {"field": "status", "in": ["WAITING"]}],
                         want=waiting, marked=waiting_said, label="tasks waiting on someone else")
