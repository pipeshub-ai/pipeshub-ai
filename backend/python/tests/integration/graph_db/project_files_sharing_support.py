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
