# pyright: ignore-file

"""
Linear on the simulator: the records themselves
===============================================

The other files compare who may read what. These cases compare what is stored: ``LinearExpected`` builds each record from
Linear's own answers, as the live suite does, and the graph must hold it field by field and edge by edge.

  TC-LNSIM-REC-001  Issues (in progress, to do, a sub-issue, done), a link, a document, and a file linked from an issue and
                    one from a project [B]
  TC-LNSIM-REC-002  The PipesHub user who connected the connector, under another address than the connected Linear account,
                    is linked to it and reads exactly what it reads [E]
  TC-LNSIM-REC-003  A colleague with no Linear account is refused an issue, a link, a document and a file by the record
                    route itself, and is not shown the connector [E]
"""

import os

import pytest
from app.models.entities import Record, RecordType

from connectors.linear.linear_expected import LinearExpected
from connectors.linear.sim_instances import email_of, workspace
from connectors.linear.sim_world import LinearWorld, file_record_id, succeeded
from helper.authenticated_identity import assert_authenticated_identity_link
from helper.record_access import record_access_status_as_admin, wait_for_record_access
from helper.second_user import SecondUser
from validation.graph_entity_validator import assert_graph_entity_with_edges

# The processor stamps these when it writes; no test can know them.
SKIP = frozenset({"created_at", "updated_at"})


@pytest.mark.integration
@pytest.mark.linear_sim
@pytest.mark.asyncio(loop_scope="session")
class TestLinearSimRecords:

    async def test_tc_lnsim_rec_001_fields_and_edges(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace()))
        linear, eng = w.sim.datasource(), w.ident("teams", "ENG")

        async def stored(expected: Record, entity: str) -> None:
            actual = await w.graph.get_typed_record_by_external_id(w.connector_id, expected.external_record_id)
            assert actual is not None, f"no record of {expected.record_name!r}"
            await assert_graph_entity_with_edges(
                expected, actual, entity=entity, connector_id=w.connector_id, graph_provider=w.graph, skip_compare=SKIP)

        for key in ("eng-1", "eng-2", "eng-3", "eng-4"):
            await stored(await LinearExpected.ticket_record(
                w.ident("issues", key), connector_id=w.connector_id, datasource=linear), "ticket_record")
        issue, done, project = [await w.graph.get_record_by_external_id(w.connector_id, w.ident(kind, key))
                                for kind, key in (("issues", "eng-1"), ("issues", "eng-4"), ("projects", "p1"))]
        await stored(await LinearExpected.link_record(
            w.ident("attachments", "a1"), connector_id=w.connector_id, datasource=linear, team_id=eng,
            parent_node_id=issue.id), "link_record")
        await stored(await LinearExpected.webpage_record(
            w.ident("documents", "d1"), connector_id=w.connector_id, datasource=linear, team_id=eng,
            parent_node_id=issue.id), "webpage_record")
        # A file is named by the text of the link to it.
        for key, name, parent, kind in (("empty", "e", done, RecordType.TICKET), ("spec", "spec", project, RecordType.PROJECT)):
            upload = next(u for u in w.sim.expected()["uploads"] if u["key"] == key)
            await stored(LinearExpected.file_record(
                upload["url"], name, parent_external_id=parent.external_record_id, parent_record_type=kind,
                team_id=eng, connector_id=w.connector_id, parent_weburl=parent.weburl,
                parent_created_at=parent.source_created_at, parent_updated_at=parent.source_updated_at,
                parent_node_id=parent.id, size_in_bytes=upload["size"]), "file_record")

    async def test_tc_lnsim_rec_002_the_creator_reads_what_the_account_reads(self, linear_world: LinearWorld) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace()))
        viewer = next(u for u in w.sim.expected()["users"] if u["key"] == "sync")
        await assert_authenticated_identity_link(w.graph, w.connector_id, email_of("sync"), viewer["id"])
        creator = await w.graph.graph_find_user_by_email(os.environ["PIPESHUB_TEST_USER_EMAIL"])
        w.people = {"creator": creator["userId"], email_of("sync"): w.people[email_of("sync")]}
        held = await w.holdings()
        assert held["creator"] == held[email_of("sync")] and held["creator"], "the creator and the connected account read different records"

    async def test_tc_lnsim_rec_003_colleague_without_an_account(
        self, linear_world: LinearWorld, second_user: SecondUser,
    ) -> None:
        w = linear_world
        assert succeeded(await w.start(workspace()))
        spec = next(u["url"] for u in w.sim.expected()["uploads"] if u["key"] == "spec")
        issue = w.ident("issues", "eng-1")
        for ext in (issue, w.ident("attachments", "a1"), w.ident("documents", "d1"), file_record_id(spec, issue)):
            record = await w.record_for(ext)
            assert record_access_status_as_admin(w.client, record["id"]) == 200, "nobody can open it: a refusal proves nothing"
            wait_for_record_access(second_user, record["id"], expect_access=False,
                                   description=f"{record['recordType']} {record['recordName']!r}, with no Linear account")
        listed = second_user.get("/api/v1/connectors/?scope=team&limit=200&page=1")
        assert listed.status_code == 200 and w.connector_id not in listed.text, "the connector is listed"
