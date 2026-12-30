"""A Claude Code session stored through the real push, processor and graph (storage and the broker are recording fakes).

Same environment as ``test_kb_push_real_backends.py``, whose fixture this uses.
"""

from __future__ import annotations

import json

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.coding_sessions.render import Origin, Place, render
from app.modules.coding_sessions.service import (
    private_collection,
    session_folder,
    store_documents,
)
from app.modules.coding_sessions.transcript import read_session

from .test_kb_push_real_backends import FakeConfig, env, record_keys  # noqa: F401 - env is a fixture

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

SID = "29e3177a-23d7-441c-ba95-336d43de4311"


def turn(n: int) -> str:
    base = {"timestamp": f"2026-12-29T08:{n:02d}:00.000Z", "cwd": "/w/shop"}
    return "\n".join([
        json.dumps({**base, "type": "user", "uuid": f"u{n}", "message": {"content": f"question {n}"}}),
        json.dumps({**base, "type": "assistant", "uuid": f"a{n}", "message": {"content": [{"type": "text", "text": f"answer {n}"}]}}),
    ])


def where(agent_id: str | None = None, folder: str = "Retry bug", at: int = 0) -> Place:
    return Place(SID, agent_id, folder, "Session", at)


def seed_folder(env, *ids: str) -> None:  # noqa: F811
    for collection in (CollectionNames.RECORDS, CollectionNames.FILES):
        env.seeded[collection.value].extend(ids)


def documents(turns: int, title: str = "Retry bug") -> list:
    lines = "\n".join([*(turn(n) for n in range(turns)), json.dumps({"type": "ai-title", "aiTitle": title})])
    return render(read_session(lines.split("\n")), Origin(SID, "shop"))


async def test_a_growing_session_updates_only_its_summary_and_last_part(env) -> None:  # noqa: F811
    folder_id = await session_folder(FakeConfig(), env.graph, env.kb_service, where(), kb_id=env.kb_id, org_id=env.org_id, user_id=env.user_id)
    seed_folder(env, folder_id)

    async def store(docs: list) -> dict:
        return dict((await store_documents(env.service, docs, kb_id=env.kb_id, folder_id=folder_id, org_id=env.org_id, user_id=env.user_id)).counts)

    first = documents(12)
    record_keys(env, *(d.external_id for d in documents(25)))
    assert await store(first) == {"created": 3}
    assert await store(first) == {"unchanged": 3}
    assert await store(documents(13)) == {"updated": 2, "unchanged": 1}
    assert await store(documents(13, "Kafka retry never resets")) == {"updated": 1, "unchanged": 2}
    assert await store(first) == {"unchanged": 3}, "an old upload that arrives late changes nothing"
    summary = await env.record(first[0].external_id)
    assert summary["recordName"].startswith("Kafka retry never resets") and summary["connectorId"] == env.kb_id
    assert (await env.graph.get_record_parent_info(env.key(first[0].external_id)))["id"] == folder_id


async def test_a_session_folder_is_renamed_and_its_delete_is_remembered(env) -> None:  # noqa: F811
    config = FakeConfig()

    async def folder(**more) -> str | None:
        return await session_folder(config, env.graph, env.kb_service, where(**more), kb_id=env.kb_id, org_id=env.org_id, user_id=env.user_id)

    async def name(folder_id: str) -> str:
        return (await env.graph.get_document(folder_id, CollectionNames.RECORDS.value))["recordName"]

    agent = await folder(agent_id="a1", folder="Fix tests")
    session = await folder(folder="Retry bug", at=5)
    seed_folder(env, agent, session)
    group = (await env.graph.get_record_parent_info(agent))["id"]
    seed_folder(env, group)
    assert (await name(session), await name(group), await name(agent)) == ("Retry bug", "Subagents", "Fix tests")
    assert (await env.graph.get_record_parent_info(group))["id"] == session
    assert await folder(folder="Kafka retry", at=6) == session and await name(session) == "Kafka retry"
    docs = documents(1)
    record_keys(env, *(d.external_id for d in docs))
    await store_documents(env.service, docs, kb_id=env.kb_id, folder_id=session, org_id=env.org_id, user_id=env.user_id)
    assert (await env.graph.delete_records_recursive([session], env.kb_id))["success"]  # what a folder delete runs
    assert await env.record(docs[0].external_id) is None
    assert await folder(folder="Kafka retry", at=7) is None and await folder(agent_id="a1", folder="Fix tests") is None


async def test_the_private_collection_is_made_once_and_only_its_owner_can_write_to_it(env) -> None:  # noqa: F811
    config = FakeConfig()
    kb_id = await private_collection(config, env.graph, env.kb_service, env.org_id, env.user_id)
    env.seeded[CollectionNames.APPS.value].append(kb_id)
    assert await private_collection(config, env.graph, env.kb_service, env.org_id, env.user_id) == kb_id
    assert await env.service.authorize(kb_id, env.user_id) == env.user_key
    stranger = f"{env.user_key}-2"
    env.seeded[CollectionNames.USERS.value].append(stranger)
    await env.graph.batch_upsert_nodes(
        [{"_key": stranger, "userId": stranger, "orgId": env.org_id, "email": f"{stranger}@example.com", "isActive": True}], CollectionNames.USERS.value,
    )
    with pytest.raises(Exception, match="not found"):
        await env.service.authorize(kb_id, stranger)
