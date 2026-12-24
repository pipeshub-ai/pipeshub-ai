"""Who may open a project's file collection, on a real store: the project shares it, lowers a role and takes access away;
the owner can't share it directly, and the project's calls change no ordinary collection. Run by
``test_kb_refusal_text_real_backends.py`` (Neo4j, ArangoDB) and ``postgres/test_kb_delete.py``."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames

if TYPE_CHECKING:
    from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

USERS, TEAMS, APPS = CollectionNames.USERS.value, CollectionNames.TEAMS.value, CollectionNames.APPS.value


async def check_only_the_project_shares_its_files(graph: IGraphDBProvider, service: KnowledgeBaseService, org_id: str) -> None:
    run = uuid.uuid4().hex[:10]
    owner, opener, viewer = people = [f"{who}-files-{run}" for who in ("owner", "opener", "viewer")]
    team = f"team-files-{run}"
    made: list[str] = []

    async def access(kb_id: str) -> dict[str, str | None]:
        listed = await service.list_kb_permissions(kb_id, owner)
        assert listed["success"], listed
        return {p.get("userId") or p["id"]: p.get("role") for p in listed["permissions"]}

    try:
        assert await graph.batch_upsert_nodes(
            [{"_key": f"key-{u}", "userId": u, "orgId": org_id, "email": f"{u}@example.com", "isActive": True} for u in people],
            USERS)
        assert await graph.batch_upsert_nodes(
            [{"_key": team, "name": team, "orgId": org_id, "createdBy": f"key-{owner}", "createdAtTimestamp": 1,
              "updatedAtTimestamp": 1}], TEAMS)
        files = await service.create_knowledge_base(
            user_id=opener, org_id=org_id, name=f"project:{run}", is_hidden=True, owner_user_id=owner,
            writer_user_ids=[opener], reader_user_ids=[viewer], team_ids=[team])
        assert files.get("success"), files
        made.append(files["id"])
        plain = await service.create_knowledge_base(user_id=owner, org_id=org_id, name=f"plain {run}")
        assert plain.get("success"), plain
        made.append(plain["id"])
        before = {owner: "OWNER", opener: "WRITER", viewer: "READER", team: None}
        assert await access(files["id"]) == before

        for refused in (
            await service.create_kb_permissions(files["id"], owner, [viewer], [], "WRITER"),
            await service.update_kb_permission(files["id"], owner, [viewer], [], "OWNER"),
            await service.remove_kb_permission(files["id"], owner, [viewer], [team]),
            await service.create_kb_permissions(plain["id"], owner, [viewer], [], "READER", by_project=True),
        ):
            assert (refused["success"], refused["code"]) == (False, 403), refused
        assert await access(files["id"]) == before
        assert await access(plain["id"]) == {owner: "OWNER"}

        # A second owner is lowered and everybody but the owner loses access, as after a change of the project.
        for role in ("OWNER", "READER"):
            assert (await service.create_kb_permissions(files["id"], owner, [opener], [], role, by_project=True))["success"]
            assert (await access(files["id"]))[opener] == role
        assert (await service.remove_kb_permission(files["id"], owner, [opener, viewer], [team], by_project=True))["success"]
        assert await access(files["id"]) == {owner: "OWNER"}
    finally:
        for keys, collection in ((made, APPS), ([team], TEAMS), ([f"key-{u}" for u in people], USERS)):
            if keys:
                await graph.delete_nodes_and_edges(keys, collection)


async def check_a_team_that_may_view_changes_no_file(graph: IGraphDBProvider, service: KnowledgeBaseService, org_id: str) -> None:
    """A project shared with a team as "Can view", and one open to the organization: whatever a member is inside the team,
    they read the files and change none. The collection is made as ``project-kb.service.ts`` makes it."""
    run = uuid.uuid4().hex[:10]
    owner, lead, writer, reader, first = people = [f"{who}-level-{run}" for who in ("owner", "lead", "writer", "reader", "first")]
    team, everyone = f"team-level-{run}", f"all_{org_id}"
    made: list[str] = []
    folders: list[str] = []
    all_team_was_there = await graph.get_document(everyone, TEAMS) is not None
    got: dict[str, tuple] = {}

    async def may(kb_id: str, label: str, user: str) -> None:
        role = await graph.get_user_kb_permission(kb_id, f"key-{user}", org_id=org_id)
        # An empty upload: the role is checked before any file is.
        upload = await service.upload_records_to_kb(kb_id, user, org_id, [], {})
        folder = await service.create_folder_in_kb(kb_id, f"by {user}", user, org_id)
        if folder.get("success"):
            folders.append(folder["id"])
        renamed = await service.updateFolder(theirs[kb_id], kb_id, user, f"renamed by {user}")
        got[label] = (role, upload.get("code") == 403, folder.get("code") == 403, renamed.get("code") == 403)

    try:
        assert await graph.batch_upsert_nodes(
            [{"_key": f"key-{u}", "userId": u, "orgId": org_id, "email": f"{u}@example.com", "isActive": True} for u in people],
            USERS)
        assert await graph.batch_upsert_nodes(
            [{"_key": team, "name": team, "orgId": org_id, "createdBy": f"key-{lead}", "createdAtTimestamp": 1,
              "updatedAtTimestamp": 1}], TEAMS)
        assert await graph.batch_create_edges(
            [{"from_id": f"key-{u}", "from_collection": USERS, "to_id": team, "to_collection": TEAMS, "type": "USER",
              "role": role, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
             for u, role in ((lead, "OWNER"), (writer, "WRITER"), (reader, "READER"))], CollectionNames.PERMISSION.value)
        # The organization's first member owns its "All" team.
        await graph.add_user_to_all_team(org_id, f"key-{first}")

        theirs: dict[str, str] = {}
        for teams in ([team], [everyone]):
            kb = await service.create_knowledge_base(
                user_id=owner, org_id=org_id, name=f"project:{run}:{teams[0]}", is_hidden=True, owner_user_id=owner,
                team_ids=teams)
            assert kb.get("success"), kb
            made.append(kb["id"])
            folder = await service.create_folder_in_kb(kb["id"], "owner's", owner, org_id)
            assert folder.get("success"), folder
            folders.append(folder["id"])
            theirs[kb["id"]] = folder["id"]

        for label, user in (("team lead", lead), ("team writer", writer), ("team reader", reader)):
            await may(made[0], label, user)
        await may(made[1], "first member", first)

        # (role on the collection, upload refused, new folder refused, rename refused)
        assert got == dict.fromkeys(("team lead", "team writer", "team reader", "first member"), ("READER", True, True, True))
    finally:
        for keys, collection in ((folders, CollectionNames.RECORDS.value), (made, APPS),
                                 ([team] if all_team_was_there else [team, everyone], TEAMS),
                                 ([f"key-{u}" for u in people], USERS)):
            if keys:
                await graph.delete_nodes_and_edges(keys, collection)


async def check_what_a_project_gives_its_teams(graph: IGraphDBProvider, service: KnowledgeBaseService, org_id: str) -> None:
    """The level the project gives a team is every member's, whatever they are inside the team; a grant made before levels
    were stored only reads, until the project's own level is set on it. An ordinary collection keeps the members' own roles."""
    run = uuid.uuid4().hex[:10]
    owner, lead, reader, named, stranger = people = [f"{who}-gives-{run}" for who in ("owner", "lead", "reader", "named", "stranger")]
    team, second, everyone = f"team-gives-{run}", f"second-gives-{run}", f"all_{org_id}"
    made: list[str] = []
    folders: list[str] = []
    all_team_was_there = await graph.get_document(everyone, TEAMS) is not None
    permission = CollectionNames.PERMISSION.value

    async def roles(kb_id: str, *who: str) -> dict[str, str | None]:
        return {u.split("-")[0]: await graph.get_user_kb_permission(kb_id, f"key-{u}", org_id=org_id) for u in who or (lead, reader)}

    async def levels(kb_id: str) -> dict[str, str | None]:
        return {p["id"]: p["teamRole"] for p in await graph.list_kb_permissions(kb_id) if p["type"] == "TEAM"}

    async def share(kb_id: str, teams: list[str], role: str | None = None, users: list[str] | None = None) -> None:
        answer = await service.create_kb_permissions(kb_id, owner, users or [], teams, role, by_project=True)
        assert answer["success"], answer

    async def as_before_levels(kb_id: str, *teams: str) -> None:
        """The grants of a project shared before: no role on them."""
        for t in teams:
            await graph.remove_kb_permission(kb_id, [], [t])
        assert await graph.batch_create_edges(
            [{"from_id": t, "from_collection": TEAMS, "to_id": kb_id, "to_collection": APPS, "type": "TEAM", "createdAtTimestamp": 1,
              "updatedAtTimestamp": 1} for t in teams], permission)
        assert await levels(kb_id) == dict.fromkeys(teams)

    async def may_add_a_folder(kb_id: str, user: str) -> bool:
        made_one = await service.create_folder_in_kb(kb_id, f"{user} {uuid.uuid4().hex[:6]}", user, org_id)
        if made_one.get("success"):
            folders.append(made_one["id"])
            return True
        assert made_one["code"] == 403, made_one
        return False

    async def new_project(**teams: list[str]) -> str:
        kb = await service.create_knowledge_base(
            user_id=owner, org_id=org_id, name=f"project:{uuid.uuid4().hex}", is_hidden=True, owner_user_id=owner, **teams)
        assert kb.get("success"), kb
        made.append(kb["id"])
        return kb["id"]

    try:
        assert await graph.batch_upsert_nodes(
            [{"_key": f"key-{u}", "userId": u, "orgId": org_id, "email": f"{u}@example.com", "isActive": True} for u in people], USERS)
        assert await graph.batch_upsert_nodes(
            [{"_key": t, "name": t, "orgId": org_id, "createdBy": f"key-{lead}", "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
             for t in (team, second)], TEAMS)
        assert await graph.batch_create_edges(
            [{"from_id": f"key-{u}", "from_collection": USERS, "to_id": t, "to_collection": TEAMS, "type": "USER", "role": role,
              "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
             for u, t, role in ((lead, team, "OWNER"), (reader, team, "READER"), (named, second, "WRITER"))], permission)
        await graph.add_user_to_all_team(org_id, f"key-{lead}")

        # "Can edit" for every member, also one who only reads in the team; nobody but the owner shares the files on.
        files = await new_project(team_ids=[team, second], writer_team_ids=[team])
        assert await levels(files) == {team: "WRITER", second: "READER"}
        assert await roles(files, lead, reader, named) == {"lead": "WRITER", "reader": "WRITER", "named": "READER"}
        assert await may_add_a_folder(files, reader)
        assert not await may_add_a_folder(files, named)
        refused = await service.create_kb_permissions(files, lead, [], [second], "WRITER", by_project=True)
        assert (refused["success"], refused["code"]) == (False, 403), refused

        # In no team and not named: no role, and nothing they may change.
        async def closed_to(kb_id: str, user: str) -> None:
            assert await roles(kb_id, user) == {user.split("-")[0]: None}
            context = await graph.get_knowledge_hub_context_permissions(f"key-{user}", org_id, kb_id, parent_type="app")
            assert not context.get("canUpload") and not context.get("canEdit"), context

        await closed_to(files, stranger)
        await closed_to(await new_project(), stranger)

        # "Can view" and back counts at once.
        await share(files, [team], "READER")
        assert await roles(files) == {"lead": "READER", "reader": "READER"}
        assert not await may_add_a_folder(files, lead)
        await share(files, [team], "WRITER")
        assert await roles(files) == {"lead": "WRITER", "reader": "WRITER"}

        # Sent without a level, as by an older caller: to read. The organization's team never gets more.
        await share(files, [team])
        await share(files, [everyone], "WRITER")
        assert await levels(files) == {team: "READER", second: "READER", everyone: "READER"}
        assert await roles(files) == {"lead": "READER", "reader": "READER"}

        # By name and through a team: the higher of what the project gives; without the name, the team's.
        for own, through_team, both in (
                ("WRITER", "READER", "WRITER"), ("READER", "WRITER", "WRITER"), ("READER", "READER", "READER")):
            await share(files, [second], through_team)
            await share(files, [], own, [named])
            assert await roles(files, named) == {"named": both}
            assert (await service.remove_kb_permission(files, owner, [named], [], by_project=True))["success"]
            assert await roles(files, named) == {"named": through_team}

        # Taken off, or out of the team: closed at once.
        assert (await service.remove_kb_permission(files, owner, [], [team, everyone], by_project=True))["success"]
        assert await roles(files) == {"lead": None, "reader": None}
        await closed_to(files, lead)

        # Shared before levels were stored and not touched since: everybody reads, also the first of the organization.
        old = await new_project(team_ids=[team, second, everyone])
        await as_before_levels(old, team, second, everyone)
        assert await roles(old, lead, reader, named) == {"lead": "READER", "reader": "READER", "named": "READER"}
        assert not await may_add_a_folder(old, lead)
        await closed_to(old, stranger)
        context = await graph.get_knowledge_hub_context_permissions(f"key-{lead}", org_id, old, parent_type="app")
        assert (context["role"], context["canUpload"], context["canEdit"]) == ("READER", False, False), context

        # An ordinary collection, shared the same way, keeps the members' own roles, and the project's service can't reach it.
        plain = await service.create_knowledge_base(user_id=owner, org_id=org_id, name=f"plain {run}")
        made.append(plain["id"])
        assert (await service.create_kb_permissions(plain["id"], owner, [], [team], ""))["success"]
        assert await roles(plain["id"]) == {"lead": "WRITER", "reader": "READER"}
        for role in ("READER", "WRITER"):
            assert await service.set_project_files_team_level(plain["id"], org_id, [team], role) == {"success": True, "changedTeams": []}
        assert await levels(plain["id"]) == {team: None}

        # What the stored project gives, set with the owner gone. Only grants that are there and name no level are raised:
        # a team that was deleted, or whose grant is missing, gets none and holds up nothing.
        await graph.delete_nodes_and_edges([f"key-{owner}"], USERS)
        await graph.remove_kb_permission(old, [], [second])
        for other_org in (f"other-{run}", ""):
            assert (await service.set_project_files_team_level(old, other_org, [team], "WRITER")).get("changedTeams", []) == []
        assert await levels(old) == {team: None, everyone: None}
        raised = await service.set_project_files_team_level(old, org_id, ["deleted-team", team, second, everyone], "WRITER")
        assert raised == {"success": True, "changedTeams": [team]}
        assert await levels(old) == {team: "WRITER", everyone: None}
        assert await roles(old) == {"lead": "WRITER", "reader": "WRITER"}
        assert await may_add_a_folder(old, reader)
        # Twice changes nothing, and what a sharing change has set is not undone.
        assert (await service.set_project_files_team_level(old, org_id, [team], "WRITER"))["changedTeams"] == []
        assert (await service.set_project_files_team_level(old, org_id, [team], "READER"))["changedTeams"] == [team]
        assert (await service.set_project_files_team_level(old, org_id, [team], "WRITER"))["changedTeams"] == []
        assert await roles(old) == {"lead": "READER", "reader": "READER"}
    finally:
        for keys, collection in ((folders, CollectionNames.RECORDS.value), (made, APPS),
                                 ([team, second] if all_team_was_there else [team, second, everyone], TEAMS),
                                 ([f"key-{u}" for u in people], USERS)):
            if keys:
                await graph.delete_nodes_and_edges(keys, collection)
