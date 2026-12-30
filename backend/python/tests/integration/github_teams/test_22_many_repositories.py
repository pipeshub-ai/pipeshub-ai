"""One instance syncing several repositories (CG35): adding one syncs it and owes no full sync, removing one takes its
records, groups, grants, code-graph build state and nothing else. Neo4j, ArangoDB and PostgreSQL against the simulated
GitHub in ``sim/``; see README.md."""

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.code_graph.build_state import BuildStateStore, sync_point_key_for

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


def _repo_of(external_id: str) -> str:
    return external_id.lstrip("/").split("/")[0]


async def test_repositories_added_to_and_removed_from_one_instance(world, org) -> None:
    gh, widgets, bob = world.gh, org["repo"], org["bob"]
    gadgets = gh.add_repo(org["org"], "gadgets", files={"g.py": "g = 1\n"})
    gadgets.collaborators[bob.id] = "read"   # bob reads gadgets only
    tools = gh.add_repo(org["org"], "tools", files={"t.py": "t = 1\n"})
    for repo, title in ((widgets, "W"), (gadgets, "G"), (tools, "T")):
        gh.add_issue(repo, title)
    world.save_repos([widgets, gadgets])
    await world.sync()
    assert await world.names("TICKET") == ["G", "W"]
    diff = await world.diff()
    assert diff.clean(), diff

    assert not world.save_repos([widgets, gadgets, tools]), "an added repository owes no full sync"
    await world.sync()
    assert await world.names("TICKET") == ["G", "T", "W"]
    diff = await world.diff()
    assert diff.clean(), diff

    code_group = (await world.groups())[f"{gadgets.id}-code-repository"]
    group_id = code_group.get("_key") or code_group.get("id")
    await BuildStateStore(world.graph).mark_requested(world.org_id, world.connector_id, group_id, 1)
    seen_by_bob = await world.visible_to(bob.email)
    assert any(_repo_of(e) == str(gadgets.id) for e in seen_by_bob), "bob reads gadgets"

    assert not world.save_repos([widgets, tools]), "a removed repository owes no full sync"
    await world.sync()
    assert await world.names("TICKET") == ["T", "W"]
    assert not [g for g in await world.groups() if g.split("-")[0] == str(gadgets.id)]
    assert await world.graph.get_sync_point(
        sync_point_key_for(group_id), CollectionNames.SYNC_POINTS.value, raise_on_error=True) is None
    assert not any(_repo_of(e) == str(gadgets.id) for e in await world.visible_to(bob.email))
    diff = await world.diff()
    assert diff.clean(), diff
