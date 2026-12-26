"""Who may open a project's file collection, on a real store: the project shares it, lowers a role and takes access away;
the owner can't share it directly, and the project's calls change no ordinary collection. Run by
``test_kb_refusal_text_real_backends.py`` (Neo4j, ArangoDB) and ``postgres/test_kb_delete.py``."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import uuid
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames, Connectors
from app.core import org_context

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

USERS, TEAMS, APPS = CollectionNames.USERS.value, CollectionNames.TEAMS.value, CollectionNames.APPS.value
ORGS = CollectionNames.ORGS.value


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
        return {p["id"]: p.get("teamRole") for p in await graph.list_kb_permissions(kb_id) if p["type"] == "TEAM"}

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
        # Also where a role was stored on its grant: the list names a level only for a project's files.
        await graph.remove_kb_permission(plain["id"], [], [team])
        assert await graph.batch_create_edges(
            [{"from_id": team, "from_collection": TEAMS, "to_id": plain["id"], "to_collection": APPS, "type": "TEAM", "role": "READER",
              "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], permission)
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


@contextlib.contextmanager
def _as_org(org_id: str) -> Iterator[None]:
    """A request of ``org_id``. An org is not bound inside another, so the one bound now is set aside."""
    token = org_context._ctx.set(None)
    try:
        with org_context.for_org(org_id, job="it"):
            yield
    finally:
        org_context._ctx.reset(token)


async def check_who_is_not_let_in_reaches_no_file(graph: IGraphDBProvider, service: KnowledgeBaseService, org_id: str) -> None:
    """Whatever a project gives its teams, a person it lets in neither by name nor through a team lists, opens, downloads,
    finds, adds, shares and deletes nothing, and is told the files are not there. Those it lets in are the controls."""
    run = uuid.uuid4().hex[:10]
    other_org = uuid.uuid4().hex[:24]  # PostgreSQL takes only an id of this form
    records, permission = CollectionNames.RECORDS.value, CollectionNames.PERMISSION.value
    names = ("owner", "member", "late", "stranger", "removed", "elsewhere")
    who = {n: f"{n}-shut-{run}" for n in names}
    owner = who["owner"]
    foreigner = f"foreigner-shut-{run}"
    team, unrelated, everyone = f"team-shut-{run}", f"unrelated-shut-{run}", f"all_{org_id}"
    all_team_was_there = await graph.get_document(everyone, TEAMS) is not None
    kbs: dict[str, str] = {}
    files: dict[str, str] = {}

    def person(user: str, org: str) -> dict:
        return {"_key": f"key-{user}", "userId": user, "orgId": org, "email": f"{user}@example.com", "isActive": True}

    def grant(src: str, src_coll: str, dst: str, dst_coll: str, **extra: str) -> dict:
        return {"from_id": src, "from_collection": src_coll, "to_id": dst, "to_collection": dst_coll,
                "createdAtTimestamp": 1, "updatedAtTimestamp": 1, **extra}

    async def reach(project: str, user: str, org: str = org_id) -> dict[str, object]:
        """What each way to the files answers: True, or the refusal's code. An upload is only refused or not."""
        kb, file, vrid, key = kbs[project], files[project], f"v-{files[project]}", f"key-{user}"

        def answer(result: dict) -> object:
            return result.get("code") if result.get("success") is False else True

        checked = await graph.check_access(key, org, node_ids=[file], virtual_record_ids=[vrid])
        return {
            "role": await graph.get_user_kb_permission(kb, key, org_id=org),
            "open": answer(await service.get_knowledge_base(kb, user)),
            "list": answer(await service.get_kb_children(kb, user)),
            "open file": file in checked.node_ids,
            "download": await graph.check_record_access_with_details(user, org, file) is not None,
            "search": await graph.get_accessible_virtual_record_ids(user, org, {"kb": [kb]}, raise_on_error=True) == {vrid: file},
            "search hit": vrid in checked.records_by_vrid,
            # No files: the check of the caller's role comes before any of them.
            "upload": code if (code := answer(await service.upload_records_to_kb(kb, user, org, [], {}))) in (403, 404) else None,
            "share": answer(await service.create_kb_permissions(kb, user, [user], [], "WRITER", by_project=True)),
        }

    async def delete(project: str, user: str) -> object:
        return (await service.delete_records_in_kb(kbs[project], [files[project]], user)).get("code")

    shut = {"role": None, "open": 404, "list": 404, "open file": False, "download": False, "search": False, "search hit": False,
            "upload": 404, "share": 404}
    reads = {"role": "READER", "open": True, "list": True, "open file": True, "download": True, "search": True,
             "search hit": True, "upload": 403, "share": 403}

    try:
        assert await graph.batch_upsert_nodes([person(u, org_id) for u in who.values()], USERS)
        with _as_org(other_org):
            assert await graph.batch_upsert_nodes([person(foreigner, other_org)], USERS)
        assert await graph.batch_upsert_nodes(
            [{"_key": t, "name": t, "orgId": org_id, "createdBy": f"key-{owner}", "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
             for t in (team, unrelated)], TEAMS)
        assert await graph.batch_create_edges(
            [grant(f"key-{who[n]}", USERS, t, TEAMS, type="USER", role="WRITER")
             for n, t in (("member", team), ("removed", team), ("elsewhere", unrelated))], permission)
        # Makes the organization's team. Nobody is in it here but those added to it.
        await graph.add_user_to_all_team(org_id, f"key-{owner}")

        for project, teams in (("can view", {"team_ids": [team]}), ("can edit", {"team_ids": [team], "writer_team_ids": [team]}),
                               ("no team", {}), ("everyone", {"team_ids": [everyone]}), ("no level", {"team_ids": [team]})):
            kb = await service.create_knowledge_base(
                user_id=owner, org_id=org_id, name=f"project:{run}:{project}", is_hidden=True, owner_user_id=owner,
                reader_user_ids=[who["removed"]], **teams)
            assert kb.get("success"), kb
            kbs[project], files[project] = kb["id"], f"file-{len(files)}-{run}"
        # A grant made before levels were stored.
        await graph.remove_kb_permission(kbs["no level"], [], [team])
        assert await graph.batch_create_edges([grant(team, TEAMS, kbs["no level"], APPS, type="TEAM")], permission)
        assert await graph.batch_upsert_nodes(
            [{"_key": files[p], "orgId": org_id, "recordName": "plan.txt", "externalRecordId": f"x-{files[p]}", "recordType": "FILE",
              "origin": "UPLOAD", "connectorId": kb, "connectorName": Connectors.KNOWLEDGE_BASE.value, "mimeType": "text/plain",
              "virtualRecordId": f"v-{files[p]}", "indexingStatus": "COMPLETED", "isDeleted": False, "version": 1,
              "createdAtTimestamp": 1, "updatedAtTimestamp": 1} for p, kb in kbs.items()], records)
        assert await graph.batch_create_edges(
            [grant(files[p], records, kb, APPS, entityType="KB") for p, kb in kbs.items()], CollectionNames.BELONGS_TO.value)

        # Out of the project and out of the team; and added to the organization's team after it was let in.
        for kb in kbs.values():
            assert (await service.remove_kb_permission(kb, owner, [who["removed"]], [], by_project=True))["success"]
        assert await graph.delete_edge(f"key-{who['removed']}", USERS, team, TEAMS, permission)
        await graph.add_user_to_all_team(org_id, f"key-{who['late']}")

        # Those it lets in, so that a refusal below is not one everybody gets.
        for project in ("can view", "no level"):
            assert await reach(project, who["member"]) == reads, project
            assert await delete(project, who["member"]) == 403, project
        assert await reach("can edit", who["member"]) == {**reads, "role": "WRITER", "upload": None}
        assert await reach("everyone", who["late"]) == reads
        assert await delete("everyone", who["late"]) == 403

        for project in kbs:
            outside = [who["stranger"], who["removed"], who["elsewhere"]]
            outside += [who["late"]] if project != "everyone" else [who["member"]]
            outside += [who["member"]] if project == "no team" else []
            for user in outside:
                assert await reach(project, user) == shut, (project, user)
                assert await delete(project, user) == 404, (project, user)
            # From their own organization, and with their id in a request of this one.
            with _as_org(other_org):
                assert await reach(project, foreigner, other_org) == shut, project
                assert await delete(project, foreigner) == 404, project
            assert await reach(project, foreigner) == shut, project
            assert await delete(project, foreigner) == 404, project
        assert await graph.get_existing_record_keys(list(files.values())) == set(files.values())
    finally:
        with _as_org(other_org):
            await graph.delete_nodes_and_edges([f"key-{foreigner}"], USERS)
        for keys, collection in ((list(files.values()), records), (list(kbs.values()), APPS),
                                 ([team, unrelated] if all_team_was_there else [team, unrelated, everyone], TEAMS),
                                 ([f"key-{u}" for u in who.values()], USERS)):
            if keys:
                await graph.delete_nodes_and_edges(keys, collection)


async def check_a_limit_only_takes_away(graph: IGraphDBProvider, service: KnowledgeBaseService, org_id: str) -> None:
    """``limit_project_files_access`` over every edge into the collection, before and after: what the project doesn't name goes, a
    higher role is lowered, nothing is new and no role is higher. Another organization's collection, an ordinary one and a missing
    one answer the same and stay as they are."""
    run = uuid.uuid4().hex[:10]
    names = ("owner", "editor", "viewer", "former", "inactive", "stranger")
    owner, editor, viewer, former, inactive, stranger = people = [f"{who}-limit-{run}" for who in names]
    team, editors, dropped, everyone = teams_made = [f"{t}-limit-{run}" for t in ("team", "editors", "dropped", "everyone")]
    other_org = f"other-{run}"
    made: list[str] = []
    rank = {"READER": 1, "WRITER": 2, "OWNER": 3, None: 0}

    async def edges(kb_id: str) -> dict[str, str | None]:
        got = await graph.get_edges_to_node(f"{APPS}/{kb_id}", CollectionNames.PERMISSION.value, raise_on_error=True)
        return {str(e.get("from_id") or str(e["_from"]).split("/", 1)[1]): e.get("role") or None for e in got}

    async def grant(kb_id: str, holder: str, role: str | None) -> None:
        user = holder in people
        assert await graph.batch_create_edges(
            [{"from_id": f"key-{holder}" if user else holder, "from_collection": USERS if user else TEAMS, "to_id": kb_id,
              "to_collection": APPS, "type": "USER" if user else "TEAM", **({"role": role} if role else {}),
              "createdAtTimestamp": 1, "updatedAtTimestamp": 1}], CollectionNames.PERMISSION.value)

    async def limit(kb_id: str, users: dict[str, str], teams: dict[str, str], org: str = org_id) -> dict[str, int] | None:
        before = await edges(kb_id)
        with contextlib.nullcontext() if org_context.peek() is not None else org_context.for_org(org_id, job="it"):
            answer = await graph.limit_project_files_access(kb_id, org, users, teams)
        after = await edges(kb_id)
        assert set(after) <= set(before), "a grant was added"
        assert all(rank[role] <= rank[before[who]] for who, role in after.items()), "a role was raised"
        assert answer is not None or after == before
        return answer

    try:
        assert await graph.batch_upsert_nodes(
            [{"_key": f"key-{u}", "userId": u, "orgId": org_id, "email": f"{u}@example.com", "isActive": True} for u in people], USERS)
        assert await graph.batch_upsert_nodes(
            [{"_key": t, "name": t, "orgId": org_id, "createdBy": f"key-{owner}", "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
             for t in teams_made], TEAMS)
        files = await service.create_knowledge_base(
            user_id=owner, org_id=org_id, name=f"project:{run}", is_hidden=True, owner_user_id=owner,
            writer_user_ids=[editor, viewer], reader_user_ids=[inactive], writer_team_ids=[team, editors])
        assert files.get("success"), files
        plain = await service.create_knowledge_base(user_id=owner, org_id=org_id, name=f"plain limit {run}")
        assert plain.get("success"), plain
        made += [files["id"], plain["id"]]
        kb = files["id"]
        await grant(kb, former, "OWNER")
        for late in (dropped, everyone):
            await grant(kb, late, None)
        await grant(plain["id"], viewer, "WRITER")
        # Somebody deactivated since holds their grant still, though no list of the collection shows it.
        assert await graph.batch_upsert_nodes([{"_key": f"key-{inactive}", "isActive": False}], USERS)
        gives = {owner: "OWNER", editor: "WRITER", viewer: "READER", stranger: "WRITER"}
        gives_teams = {team: "READER", editors: "WRITER"}

        # An ordinary collection, another organization's and a missing one.
        assert await limit(plain["id"], {owner: "OWNER"}, {}) is None
        assert await limit(kb, gives, gives_teams, other_org) is None
        assert await limit(f"none-{run}", gives, gives_teams) is None

        assert await limit(kb, gives, {**gives_teams, f"unknown-{run}": "WRITER"}) == {"closed": 4, "lowered": 2, "ownersLeft": 0, "owned": True}
        assert await edges(kb) == {f"key-{owner}": "OWNER", f"key-{editor}": "WRITER", f"key-{viewer}": "READER",
                                   team: "READER", editors: "WRITER"}
        assert await limit(kb, gives, gives_teams) == {"closed": 0, "lowered": 0, "ownersLeft": 0, "owned": True}

        # The owner the project names holds no grant yet: the one who does keeps theirs, everybody else is limited all the same.
        assert await limit(kb, {stranger: "OWNER"}, {}) == {"closed": 4, "lowered": 0, "ownersLeft": 1, "owned": False}
        assert await edges(kb) == {f"key-{owner}": "OWNER"}
        # The deactivated owner of a project keeps it, and is lowered once somebody else owns it.
        assert await graph.batch_upsert_nodes([{"_key": f"key-{owner}", "isActive": False}], USERS)
        assert await limit(kb, {owner: "OWNER"}, {}) == {"closed": 0, "lowered": 0, "ownersLeft": 0, "owned": True}
        await grant(kb, stranger, "OWNER")
        assert await limit(kb, {stranger: "OWNER", owner: "READER"}, {}) == {"closed": 0, "lowered": 1, "ownersLeft": 0, "owned": True}
        assert await edges(kb) == {f"key-{owner}": "READER", f"key-{stranger}": "OWNER"}
        assert await edges(plain["id"]) == {f"key-{owner}": "OWNER", f"key-{viewer}": "WRITER"}
    finally:
        for keys, collection in ((made, APPS), (teams_made, TEAMS), ([f"key-{u}" for u in people], USERS)):
            if keys:
                await graph.delete_nodes_and_edges(keys, collection)


async def check_an_owner_is_a_user_of_the_organization(graph: IGraphDBProvider, service: KnowledgeBaseService, org_id: str) -> None:
    """While the owner a project names holds no grant, only a user of the organization is kept as an owner of its files. The named
    owner is then given the grant, if they are an active user of the organization, and the kept one's goes."""
    run = uuid.uuid4().hex[:10]
    named, former, inactive = people = [f"{who}-owner-{run}" for who in ("named", "former", "inactive")]
    elsewhere, unknown, whole, other_org = f"elsewhere-{run}", f"unknown-{run}", f"whole-{run}", uuid.uuid4().hex[:24]
    made: list[str] = []

    async def edges(kb_id: str) -> dict[str, str | None]:
        got = await graph.get_edges_to_node(f"{APPS}/{kb_id}", CollectionNames.PERMISSION.value, raise_on_error=True)
        return {str(e.get("from_id") or str(e["_from"]).split("/", 1)[1]): e.get("role") or None for e in got}

    async def grant(kb_id: str, key: str, collection: str = USERS) -> None:
        assert await graph.batch_create_edges(
            [{"from_id": key, "from_collection": collection, "to_id": kb_id, "to_collection": APPS,
              "type": "ORG" if collection == ORGS else "USER", "role": "OWNER", "createdAtTimestamp": 1, "updatedAtTimestamp": 1}],
            CollectionNames.PERMISSION.value)

    async def limit(kb_id: str, users: dict[str, str]) -> dict[str, int] | None:
        with contextlib.nullcontext() if org_context.peek() is not None else org_context.for_org(org_id, job="it"):
            return await graph.limit_project_files_access(kb_id, org_id, users, {})

    async def in_other_org(call: Callable[[], Awaitable]) -> object:
        """``call()`` as a request of the other organization, whatever is bound here."""
        async def run_it() -> object:
            with org_context.for_org(other_org, job="it"):
                return await call()
        return await asyncio.create_task(run_it(), context=contextvars.Context())

    async def write_elsewhere() -> bool:
        return await graph.batch_upsert_nodes(
            [{"_key": elsewhere, "userId": elsewhere, "orgId": other_org, "email": f"{elsewhere}@example.com", "isActive": True}], USERS)

    try:
        assert await graph.batch_upsert_nodes(
            [{"_key": f"key-{u}", "userId": u, "orgId": org_id, "email": f"{u}@example.com", "isActive": u != inactive} for u in people],
            USERS)
        assert await in_other_org(write_elsewhere)
        # In a store that keeps an edge between nodes only, a user of no organization is the one nobody knows.
        assert await graph.batch_upsert_nodes([{"_key": unknown, "email": f"{unknown}@example.com", "isActive": True}], USERS)
        assert await graph.batch_upsert_nodes([{"_key": whole, "accountType": "enterprise", "isActive": True, "name": whole}], ORGS)
        files = await service.create_knowledge_base(
            user_id=former, org_id=org_id, name=f"project:{run}", is_hidden=True, owner_user_id=former)
        plain = await service.create_knowledge_base(user_id=former, org_id=org_id, name=f"plain owner {run}")
        assert files.get("success") and plain.get("success"), (files, plain)
        made += [files["id"], plain["id"]]
        kb, gives = files["id"], {named: "OWNER"}

        for key, collection in ((elsewhere, USERS), (unknown, USERS), (whole, ORGS)):
            await grant(kb, key, collection)
        assert await edges(kb) == {f"key-{former}": "OWNER", elsewhere: "OWNER", unknown: "OWNER", whole: "OWNER"}
        assert await limit(kb, gives) == {"closed": 3, "lowered": 0, "ownersLeft": 1, "owned": False}
        assert await edges(kb) == {f"key-{former}": "OWNER"}

        # None of them is kept for being the only owner either.
        await graph.remove_kb_permission(kb, [f"key-{former}"], [])
        for key, collection in ((elsewhere, USERS), (unknown, USERS), (whole, ORGS)):
            await grant(kb, key, collection)
            assert await limit(kb, gives) == {"closed": 1, "lowered": 0, "ownersLeft": 0, "owned": False}, key
            assert await edges(kb) == {}

        await grant(kb, f"key-{former}")
        for kb_id, who, code in ((kb, inactive, 410), (kb, elsewhere, 410), (kb, f"none-{run}", 410), (plain["id"], named, 403),
                                 (f"none-{run}", named, 404)):
            refused = await service.give_project_files_to_owner(kb_id, who)
            assert (refused["success"], refused["code"]) == (False, code), (who, refused)
        # The other organization's request finds no such collection, for its own user either.
        refused = await in_other_org(lambda: service.give_project_files_to_owner(kb, elsewhere))
        assert (refused["success"], refused["code"]) == (False, 404), refused
        assert await edges(kb) == await edges(plain["id"]) == {f"key-{former}": "OWNER"}

        # With no owner named, as for one who is gone, nobody is kept as one.
        assert await limit(kb, {named: "WRITER", former: "READER"}) == {"closed": 0, "lowered": 1, "ownersLeft": 0, "owned": False}
        assert await edges(kb) == {f"key-{former}": "READER"}
        await grant(kb, f"key-{former}")

        assert (await service.give_project_files_to_owner(kb, named))["success"]
        assert await edges(kb) == {f"key-{former}": "OWNER", f"key-{named}": "OWNER"}
        assert await limit(kb, {**gives, former: "READER"}) == {"closed": 0, "lowered": 1, "ownersLeft": 0, "owned": True}
        # A lower role is raised.
        assert (await service.give_project_files_to_owner(kb, former))["success"]
        assert await edges(kb) == {f"key-{former}": "OWNER", f"key-{named}": "OWNER"}
        assert await limit(kb, gives) == {"closed": 1, "lowered": 0, "ownersLeft": 0, "owned": True}
        assert await edges(kb) == {f"key-{named}": "OWNER"}
    finally:
        for keys, collection in ((made, APPS), ([*(f"key-{u}" for u in people), unknown], USERS), ([whole], ORGS)):
            if keys:
                await graph.delete_nodes_and_edges(keys, collection)
        await in_other_org(lambda: graph.delete_nodes_and_edges([elsewhere], USERS))
