"""An ArangoDB whose apps rule is an earlier generation takes this build's writes: a database an earlier build raised to generation 9 (a rule
with syncStartClock and syncStartedAtStore only) is widened by this build (generation 10), as is a generation-8 one. The rule is strict with
additionalProperties false, so a field the live rule lacks refuses the write (and a licensed start is redelivered for ever). Real ArangoDB."""
from __future__ import annotations

import contextlib
import copy
import logging
import os
import uuid

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.sync import resume_claim as rc
from tests.support.require_service import missing_when_required

LOG = logging.getLogger("apps_rule_upgrade")
APPS = CollectionNames.APPS.value
pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]


@pytest.fixture(autouse=True)
def _needs_arangodb() -> None:
    if not os.getenv("ARANGO_IT_URL"):
        missing_when_required("ARANGO_IT_URL is not set")  # a skip, a failure where the job sets REQUIRE_SERVICES=1


def _app_doc(key: str) -> dict:
    return {"_key": key, "id": key, "orgId": "o-q15", "name": "q15", "type": "S3", "appGroup": "S3", "scope": "team", "isActive": True,
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "status": "IDLE"}


async def _writes(provider, key: str) -> dict:
    """The three writes of this build that carry syncStartedAtStoreFor: a run start, a licensed start, the store-clock correction."""
    from app.connectors.core.sync.sync_runner import write_app_status

    out = {}
    rc.expect_store()
    x = rc.run_start_stamp(key)
    try:
        await write_app_status(provider, LOG, key, "SYNCING", run_started=True, raise_on_error=True, at_ms=x)
        out["run_start"] = "ok"
    except Exception as e:
        out["run_start"] = f"refused {type(e).__name__}"
    rc.store_decided()
    try:
        ok = await provider.update_node_fields_if_match(key, APPS, {rc.START_AT_STORE: x + 1, rc.START_AT_STORE_FOR: x, rc.START_CLOCK: "store"},
                                                        {"lastSyncStartedAtTimestamp": x})
        out["correction"] = "ok" if ok else "not applied"
    except Exception as e:
        out["correction"] = f"refused {type(e).__name__}"
    try:
        ok = await provider.update_node_fields_if_match(key, APPS, {"updatedAtTimestamp": 5, **rc.heartbeat_fields(), rc.HB_SEEN_VALUE: 4, rc.HB_SEEN_AT: 6}, {"id": key} if False else {"status": "SYNCING"})
        out["heartbeat"] = "ok" if ok else "not applied"
    except Exception as e:
        out["heartbeat"] = f"refused {type(e).__name__}"
    try:
        got = await rc.begin_licence(provider, key, "tok-q15", "SYNCING")
        out["begin_licence"] = repr(got)
    except Exception as e:
        out["begin_licence"] = f"refused {type(e).__name__}"
    out["row"] = {k: (await provider.get_document(key, APPS) or {}).get(k) for k in ("status", rc.START_CLOCK, rc.START_AT_STORE_FOR, "bootResumeToken")}
    rc.reset_pod_clock_state()
    return out


@pytest.mark.parametrize("live_rule", ["gen8", "gen9_earlier_build"])
async def test_an_install_at_an_earlier_rule_takes_this_builds_writes(live_rule) -> None:
    from app.schema.arango.documents import APP_SCHEMA_GENERATION, app_schema
    from tests.integration.real_graph import connect_arango

    db = f"apps_rule_upgrade_{live_rule}"
    first = await connect_arango(LOG, db)
    rule = copy.deepcopy(app_schema)
    for field in (rc.START_AT_STORE_FOR, rc.HB_CLOCK, rc.HB_SEEN_VALUE, rc.HB_SEEN_AT):
        rule["rule"]["properties"].pop(field)
    if live_rule == "gen8":
        rule["rule"]["properties"].pop(rc.START_CLOCK)
        rule["rule"]["properties"].pop(rc.START_AT_STORE)
        rule["rule"]["$comment"] = "pipeshub-app-schema gen=8"
    else:
        rule["rule"]["$comment"] = "pipeshub-app-schema gen=9"  # what c81e5e4aae installed
    assert await first.http_client.update_collection_schema(APPS, rule)
    with contextlib.suppress(Exception):
        await first.disconnect()
    second = await connect_arango(LOG, db)  # a process of this build starts
    live = await second.http_client.apps_guard.live_generation()
    key = f"q15-{uuid.uuid4().hex[:8]}"
    assert await second.create_node_if_absent(key, APPS, _app_doc(key))
    out = await _writes(second, key)
    schema = await second.http_client.get_collection_schema(APPS)
    has_for = rc.START_AT_STORE_FOR in ((schema or {}).get("rule", {}).get("properties", {}))
    assert live == APP_SCHEMA_GENERATION, f"the live generation after a start of this build is {live}"
    assert has_for
    with contextlib.suppress(Exception):
        await second.delete_nodes_and_edges([key], APPS)
    with contextlib.suppress(Exception):
        await second.disconnect()
    assert out["run_start"] == "ok" and out["correction"] == "ok" and out["begin_licence"] == "True", f"{live_rule}: this build's writes refused on the live rule: {out}"
    assert out["heartbeat"] == "ok", f"{live_rule}: the heartbeat's clock fields were refused: {out}"
