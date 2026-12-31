"""Whom the connector could not link, as an admin reads it after a real run on a real graph store.

The run goes through the product's own runner, which stores what the connector reports, and is read back as
``GET /connectors/{id}/permissions/status`` reads it.
"""

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.sources.github_teams import users as users_mod
from app.services.permissions import access_status
from tests.integration.github_teams.helpers import fail

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture(autouse=True)
def _profiles_are_read_again() -> None:
    users_mod._recent_profiles.clear()


async def _run(world) -> list[dict]:
    if world.connector is None:
        await world.start()
    world.gh.tick(180)
    await run_sync_task(world.connector, world.connector_id, world.graph, world.logger)
    app = await world.graph.get_document(world.connector_id, CollectionNames.APPS.value, raise_on_error=True)
    assert app["status"] == "IDLE"
    return [{k: v for k, v in w.items() if v is not None} for w in access_status.status(app)["warnings"]]


async def test_the_admin_is_told_who_was_not_linked_until_everybody_is(world, org) -> None:
    gh, repo = world.gh, org["repo"]
    gh.add_issue(repo, "Issue")
    dave, vendor = gh.add_user("dave", None), gh.add_user("vendor", None)
    org["org"].members[dave.id] = "member"
    repo.collaborators[dave.id] = repo.collaborators[vendor.id] = "read"
    named = {"code": "github_people_not_linked", "items": 2, "people": ["dave", "vendor"]}
    assert await _run(world) == [named]

    # GitHub does not list the outside collaborators this time: nobody is taken off for it.
    fail(world, "/orgs/acme/outside_collaborators", 502, times=4)
    assert await _run(world) == [named, {"code": "github_people_unread"}]

    dave.email = "dave@acme.com"
    del repo.collaborators[vendor.id]
    users_mod._recent_profiles.clear()
    assert await _run(world) == []


async def test_a_repository_of_a_user_account_names_its_collaborators(world, org) -> None:
    gh = world.gh
    friend = gh.add_user("friend", None)
    solo = gh.add_repo(org["admin"], "solo", files={"README.md": "# solo\n"})
    solo.collaborators[friend.id] = "read"
    world.configure([solo])
    assert await _run(world) == [{"code": "github_people_not_linked", "items": 1, "people": ["friend"]}]
