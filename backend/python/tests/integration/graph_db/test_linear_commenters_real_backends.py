"""Linear commenters on real Neo4j, ArangoDB and PostgreSQL: the whole sync links who wrote an issue's comments and stores
how many it read, a comment deleted in Linear leaves the edges with the next read, and the issues stored before the
connector wrote commenters get theirs from the backfill, which then stamps the connector.

Linear's servers are the fake of ``linear_workspace``. Environment: as ``test_linear_access_real_backends``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_processor import commenters as commenters_module
from app.connectors.core.base.data_processor.commenters import (
    COMMENTER_COUNT_FIELD,
    COMMENTERS_BACKFILL_VERSION,
    COMMENTERS_PARTIAL_FIELD,
)
from tests.integration.graph_db.linear_workspace import Comment
from tests.integration.graph_db.test_linear_access_real_backends import (
    _Env,
    _people,
    linear_env,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from tests.integration.graph_db.linear_workspace import Issue

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def env(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Env]:
    async with linear_env(request.param, monkeypatch) as environment:
        yield environment


async def _commenters(env: _Env, issue: Issue) -> tuple[set[str], int | None, bool | None]:
    """The emails the issue's record links, its ``commenterCount`` and its ``commentersPartial``. The fake names no
    assignee or creator, so every person the record links is a commenter."""
    record = await env.record(issue.id)
    assert record is not None
    people = await env.graph.get_record_people(record["id"], env.org_id)
    return {p["email"] for p in people}, record.get(COMMENTER_COUNT_FIELD), record.get(COMMENTERS_PARTIAL_FIELD)


async def test_a_sync_links_the_commenters_and_a_deleted_comment_leaves_with_the_next_read(env: _Env) -> None:
    p = await _people(env, "alice", "bob")
    ws = env.ws
    team = ws.team("ENG", members=[p["sync"], p["alice"], p["bob"]])
    talk = ws.issue(team, "Login fails", comments=[
        Comment("seen it", p["alice"]), Comment("me too", p["bob"]), Comment("linked a PR", None),
    ])
    quiet = ws.issue(team, "Nobody said anything")
    unknown = ws.issue(team, "Asked by an old account", comments=[Comment("hello", None, by_app=False)])
    relayed = ws.issue(team, "Raised in Slack", comments=[Comment("from Slack", None, external="Dana")])
    apps = ws.issue(team, "Only apps", comments=[Comment("linked a PR", None), Comment("deployed", ws.user("Deploy bot", app=True))])

    await env.full_sync()
    assert await _commenters(env, talk) == ({p["alice"].email, p["bob"].email}, 2, False)
    assert await _commenters(env, quiet) == (set(), 0, False)
    # A comment with no user that no app wrote may be a person of the org: counted, never linked, so the record is marked.
    assert await _commenters(env, unknown) == (set(), 1, True)
    # An integration's external user is not a Linear user, but may be a person of the org: counted, never linked.
    assert await _commenters(env, relayed) == (set(), 1, True)
    # An app, with no user or with an app account, is nobody: nobody commented, exactly.
    assert await _commenters(env, apps) == (set(), 0, False)
    assert (await env.graph.get_commenter_backfill_stamps(env.org_id, [env.connector_id])).get(
        env.connector_id) == COMMENTERS_BACKFILL_VERSION

    talk.comments = [c for c in talk.comments if c.user is not p["bob"]]
    await env.full_sync()
    assert await _commenters(env, talk) == ({p["alice"].email}, 1, False)


async def test_issues_stored_before_the_connector_wrote_commenters_get_them_from_the_backfill(
    env: _Env, monkeypatch: pytest.MonkeyPatch,
) -> None:
    p = await _people(env, "alice")
    ws = env.ws
    team = ws.team("ENG", members=[p["sync"], p["alice"]])
    issue = ws.issue(team, "Login fails", comments=[Comment("seen it", p["alice"])])

    writers = commenters_module.COMMENTER_WRITERS
    monkeypatch.setattr(commenters_module, "COMMENTER_WRITERS", writers - {Connectors.LINEAR})
    await env.sync()
    assert await _commenters(env, issue) == (set(), None, None)
    assert not (await env.graph.get_commenter_backfill_stamps(env.org_id, [env.connector_id])).get(env.connector_id)

    monkeypatch.setattr(commenters_module, "COMMENTER_WRITERS", writers)
    await env.sync()  # nothing changed in Linear: only the backfill reads the issue
    assert await _commenters(env, issue) == ({p["alice"].email}, 1, False)
    assert (await env.graph.get_commenter_backfill_stamps(env.org_id, [env.connector_id])).get(
        env.connector_id) == COMMENTERS_BACKFILL_VERSION
