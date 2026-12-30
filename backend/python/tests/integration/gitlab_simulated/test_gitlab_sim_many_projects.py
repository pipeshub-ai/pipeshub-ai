"""One instance syncing several projects (CG35), team and personal: an added project syncs and owes no full sync; a
removed one takes its records, groups, grants and code-graph build state, and the others keep theirs."""

import copy

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.registry.code_indexing_flags import code_filters_need_full_sync
from app.modules.code_graph.build_state import BuildStateStore, sync_point_key_for

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


def _save_projects(world, projects) -> bool:
    """The admin edits the project list; the product's own rule decides whether a full sync is owed."""
    old = copy.deepcopy(world.config)
    world.config["filters"]["sync"]["values"]["project_ids"] = {
        "operator": "in", "type": "multiselect", "value": [p.path_with_namespace for p in projects]}
    needs = code_filters_need_full_sync(old, world.config)
    if needs and world.synced_once:
        world.pending_full_sync = True
    return needs


def _of(project, group_ids) -> list[str]:
    return [g for g in group_ids if g.split("-")[0] == str(project.id)]


async def _many_projects(world, org) -> None:
    gl, widgets, dev, olga = world.gl, org["project"], org["dev"], org["olga"]
    gadgets = gl.add_project(org["group"], "gadgets", members={dev: 30, olga: 20}, files={"g.py": "g = 1\n"})
    tools = gl.add_project(org["group"], "tools", members={dev: 30}, files={"t.py": "t = 1\n"})
    for p, title in ((widgets, "W"), (gadgets, "G"), (tools, "T")):
        gl.add_issue(p, title, author=dev)
    _save_projects(world, [widgets, gadgets])
    await world.sync()
    assert await world.names("TICKET") == ["G", "W"]
    # A personal instance is read by its owner alone; a team one by each project's members.
    assert bool(await world.visible_to(olga.email)) is not world.personal, "olga reads gadgets (team)"

    assert not _save_projects(world, [widgets, gadgets, tools]), "an added project owes no full sync"
    await world.sync()
    assert await world.names("TICKET") == ["G", "T", "W"]

    code = (await world.groups())[f"{gadgets.id}-code-repository"]
    group_id = code.get("_key") or code.get("id")
    await BuildStateStore(world.graph).mark_requested(world.org_id, world.connector_id, group_id, 1)
    reader = world.creator_email if world.personal else dev.email
    widgets_seen = {e for e in await world.visible_to(reader) if widgets.path_with_namespace in e or str(widgets.id) in e}
    assert widgets_seen

    assert not _save_projects(world, [widgets, tools]), "a removed project owes no full sync"
    await world.sync()
    assert await world.names("TICKET") == ["T", "W"]
    assert not _of(gadgets, {k for k, d in (await world.groups()).items() if not d.get("isDeletedAtSource")})
    assert await world.graph.get_sync_point(
        sync_point_key_for(group_id), CollectionNames.SYNC_POINTS.value, raise_on_error=True) is None
    assert not await world.visible_to(olga.email), "olga read only gadgets"
    assert widgets_seen <= await world.visible_to(reader), "the other projects keep their records and grants"


async def test_projects_added_to_and_removed_from_one_team_instance(world, org) -> None:
    await _many_projects(world, org)


@pytest.mark.personal
async def test_projects_added_to_and_removed_from_one_personal_instance(world, org) -> None:
    await _many_projects(world, org)
