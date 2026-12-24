"""Who may open a project's file collection, on a real store: the project shares it, lowers a role and takes access away;
the owner can't share it directly, and the project's calls change no ordinary collection. Run by
``test_kb_refusal_text_real_backends.py`` (Neo4j, ArangoDB) and ``postgres/test_kb_delete.py``."""

from __future__ import annotations

import contextlib
import uuid
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.core import org_context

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


async def check_a_limit_only_takes_away(graph: IGraphDBProvider, service: KnowledgeBaseService, org_id: str) -> None:
    """``limit_project_files_access`` over every edge into the collection, before and after: what the project doesn't name goes, a
    higher role is lowered, nothing is new and no role is higher. Another organization's collection, an ordinary one and a missing
    one answer the same and stay as they are."""
    run = uuid.uuid4().hex[:10]
    names = ("owner", "editor", "viewer", "former", "inactive", "stranger")
    owner, editor, viewer, former, inactive, stranger = people = [f"{who}-limit-{run}" for who in names]
    team, dropped, everyone = f"team-limit-{run}", f"dropped-limit-{run}", f"everyone-limit-{run}"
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

    async def limit(kb_id: str, users: dict[str, str], teams: list[str], org: str = org_id) -> dict[str, int] | None:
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
             for t in (team, dropped, everyone)], TEAMS)
        files = await service.create_knowledge_base(
            user_id=owner, org_id=org_id, name=f"project:{run}", is_hidden=True, owner_user_id=owner,
            writer_user_ids=[editor, viewer], reader_user_ids=[inactive], team_ids=[team])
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

        # An ordinary collection, another organization's and a missing one.
        assert await limit(plain["id"], {owner: "OWNER"}, []) is None
        assert await limit(kb, gives, [team], other_org) is None
        assert await limit(f"none-{run}", gives, [team]) is None

        assert await limit(kb, gives, [team, f"unknown-{run}"]) == {"closed": 4, "lowered": 1, "ownersLeft": 0}
        assert await edges(kb) == {f"key-{owner}": "OWNER", f"key-{editor}": "WRITER", f"key-{viewer}": "READER", team: None}
        assert await limit(kb, gives, [team]) == {"closed": 0, "lowered": 0, "ownersLeft": 0}

        # The owner the project names holds no grant yet: the one who does keeps theirs, everybody else is limited all the same.
        assert await limit(kb, {stranger: "OWNER"}, []) == {"closed": 3, "lowered": 0, "ownersLeft": 1}
        assert await edges(kb) == {f"key-{owner}": "OWNER"}
        # The deactivated owner of a project keeps it, and is lowered once somebody else owns it.
        assert await graph.batch_upsert_nodes([{"_key": f"key-{owner}", "isActive": False}], USERS)
        assert await limit(kb, {owner: "OWNER"}, []) == {"closed": 0, "lowered": 0, "ownersLeft": 0}
        await grant(kb, stranger, "OWNER")
        assert await limit(kb, {stranger: "OWNER", owner: "READER"}, []) == {"closed": 0, "lowered": 1, "ownersLeft": 0}
        assert await edges(kb) == {f"key-{owner}": "READER", f"key-{stranger}": "OWNER"}
        assert await edges(plain["id"]) == {f"key-{owner}": "OWNER", f"key-{viewer}": "WRITER"}
    finally:
        for keys, collection in ((made, APPS), ([team, dropped, everyone], TEAMS), ([f"key-{u}" for u in people], USERS)):
            if keys:
                await graph.delete_nodes_and_edges(keys, collection)
