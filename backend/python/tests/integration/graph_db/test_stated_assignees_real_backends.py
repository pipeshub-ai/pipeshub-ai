"""Issues with no assignee in a source where nobody is assigned to anything, on Neo4j, ArangoDB and PostgreSQL: no record there carries the role, so only the list of
the sources that tell of every assignee (``stated_assignees.py``) says that an issue whose node names nobody has none. Asked as an agent asks, through
``knowledgegraph__find_records``.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && pytest tests/integration/graph_db/test_stated_assignees_real_backends.py -m integration

PostgreSQL: ``scripts/pg_graph_it_local.sh`` (``tests/integration/real_graph.py`` says what it needs).
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import (
    Connectors,
    EntityOrigin,
    OriginTypes,
    ProgressStatus,
)
from app.models.entities import (
    FileRecord,
    PullRequestRecord,
    RecordType,
    TicketRecord,
)
from tests.integration.graph_db.test_role_checks_real_backends import (  # noqa: F401 - work is a fixture
    NOBODY,
    _of_org,
    _pass,
    _settled,
    work,
    world_on,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from tests.integration.graph_db.test_find_records_tracker_real_backends import World
    from tests.integration.graph_db.test_role_checks_real_backends import _Work

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
RECORDS, USERS = C.RECORDS.value, C.USERS.value
ISSUES, FREE = [f"issue{n}" for n in range(10)], ["free0", "free1"]
OF_SAM = ["issue1", "issue4", "issue7", "free1"]
TICKETS, PULLS = ({"field": "record_type", "in": [kind]} for kind in ("TICKET", "PULL_REQUEST"))


# Here and not taken from the file above: a file's PostgreSQL cases are found by its own fixture (scripts/pg_shared_graph_files.py).
@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async with world_on(request.param, monkeypatch) as w:
        yield w


def _base(w: World, name: str, connector: Connectors) -> dict[str, Any]:
    return {"id": w.key(name), "org_id": w.org, "external_record_id": w.key(name), "record_name": name, "origin": OriginTypes.CONNECTOR, "connector_name": connector,
            "connector_id": w.key("repo"), "version": 1, "indexing_status": ProgressStatus.COMPLETED.value, "extraction_status": ProgressStatus.COMPLETED.value}


def _issue(w: World, name: str, assignee: str | None = None, connector: Connectors = Connectors.GITHUB_TEAMS) -> TicketRecord:
    """As the connector writes one: the assignee's login beside the numeric id it is linked by."""
    return TicketRecord(**_base(w, name, connector), record_type=RecordType.TICKET, is_email_hidden=True, assignee=assignee, assignee_source_id=["7"] if assignee else [],
                        reporter_name="octo", creator_name="octo")


async def _repository(w: World, connector: Connectors = Connectors.GITHUB_TEAMS) -> None:
    """Ten issues with no assignee, one whose assignee is named and not linked, two pull requests of nobody and one of somebody PipesHub does not know, and two files. Mira reads all, Sam
    three issues and one of the free pull requests."""
    app, names = w.key("repo"), [*ISSUES, "named", *FREE, "pull", "file0", "file1"]
    await w.graph.batch_upsert_nodes([{"id": app, "orgId": w.org, "name": "Repository", "type": connector.value, "appGroup": "Github", "scope": "team", "isActive": True,
                                       "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], C.APPS.value)
    await _of_org(w, app)
    await w.graph.batch_upsert_nodes([{"id": w.key(m), "userId": w.key(m), "orgId": w.org, "email": w.email(m), "fullName": m.title(), "isActive": True} for m in ("mira", "sam")], USERS)
    await w.graph.batch_upsert_records([
        *(_issue(w, n, connector=connector) for n in ISSUES), _issue(w, "named", "ghost", connector),
        PullRequestRecord(**_base(w, "pull", connector), record_type=RecordType.PULL_REQUEST, assignee=["stranger"], creator_name="octo"),
        *(PullRequestRecord(**_base(w, n, connector), record_type=RecordType.PULL_REQUEST, assignee=[], creator_name="octo") for n in FREE),
        *(FileRecord(**_base(w, n, connector), record_type=RecordType.FILE, is_file=True, mime_type="text/plain") for n in ("file0", "file1"))])

    def edge(who: str, to: str, col: str, **more: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"from_id": w.key(who), "from_collection": USERS, "to_id": w.key(to), "to_collection": col, "createdAtTimestamp": 1, **more}
    await w.graph.batch_create_edges([edge(m, "repo", C.APPS.value, syncState="COMPLETED", lastSyncUpdate=1) for m in ("mira", "sam")], C.USER_APP_RELATION.value)
    await w.graph.batch_create_edges([edge(m, n, RECORDS, type="USER", role="READER") for m, read in (("mira", names), ("sam", OF_SAM)) for n in read], C.PERMISSION.value)


async def _said(w: World, who: str = "mira", of: dict[str, Any] | None = None) -> tuple[str, str]:
    ok, text = await w.call(who, where=[*NOBODY, *([of] if of else [])], limit=50)
    assert ok, text
    return next(line for line in text.splitlines() if line.startswith("Total:")), text


@pytest.mark.parametrize("checked", [False, True], ids=["not checked yet", "checked"])
async def test_ten_issues_and_nobody_assigned_are_ten(world: World, work: _Work, monkeypatch: pytest.MonkeyPatch, *, checked: bool) -> None:  # noqa: F811
    await _repository(world)
    if checked:
        await _pass(world, monkeypatch)
        await _settled(work)
        assert await world.graph.get_role_carriers(world.org, [world.key("repo")]) == {world.key("repo"): frozenset()}
    for of, count in ((TICKETS, 10), (PULLS, 2), (None, 12)):
        total, text = await _said(world, of=of)
        assert total == f"Total: {count} matching records you can open (exact)", text
        assert '"named"' not in text and '"pull"' not in text, "whoever the source names holds it, linked or not"
    assert "Not counted: 2 records" in text, "of a file the source says nothing"
    assert (await _said(world, "sam"))[0] == f"Total: {len(OF_SAM)} matching records you can open (exact)"
    # The grouping by person says the same of the same issues.
    for of, count in ((TICKETS, 10), (PULLS, 2)):
        ok, text = await world.call(where=[of], group_by={"person_role": "assignee"}, limit=0)
        assert ok and f"- (no assignee): {count} (exact)" in text and "- (assignee named, not linked): 1 (exact)" in text, text


async def test_a_source_that_is_not_listed_answers_as_before(world: World) -> None:
    await _repository(world, Connectors.ZENDESK)
    total, text = await _said(world)
    assert total.startswith("Total: 0 ") and "Not counted: 14 records" in text, text


async def test_an_issue_that_is_assigned_and_taken_back_counts_again(world: World) -> None:
    await _repository(world)
    link = {"_from": f"{RECORDS}/{world.key('issue3')}", "_to": f"{USERS}/{world.key('sam')}", "edgeType": "ASSIGNED_TO", "origin": EntityOrigin.INFERRED.value, "createdAtTimestamp": 1}
    for assignee, edges, left in (("sam", [link], 9), (None, [], 10)):
        await world.graph.batch_upsert_records([_issue(world, "issue3", assignee)])
        await world.graph.replace_record_entity_relations(world.key("issue3"), [USERS, C.PEOPLE.value], EntityOrigin.INFERRED.value, edges)
        assert (await _said(world, of=TICKETS))[0] == f"Total: {left} matching records you can open (exact)"
