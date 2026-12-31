"""The deleted-record sweep (``conversationRecordRedaction``) on a real graph store: what an answer read is a deleted
record only when the store holds the id as nothing at all.

An answer lists the record groups and apps its tools named beside the records they read. The whole task runs here; only
Node is a stand-in, which answers the pages of ids and keeps what it was asked to do. ``Store`` is the protocol of
``title_store_support`` (``load``, ``clear``, ``org``, ``scope``).
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

from app.config.constants.arangodb import CollectionNames
from app.modules.indexing.conversation_redaction import REDACT_PATH
from app.scripts import conversation_record_redaction as command
from app.services.janitor.tasks import conversation_record_redaction as tasks
from tests.unit.modules.retrieval.people_world import (
    ORG_A,
    P1,
    _rec,
    build_spec_world,
)

if TYPE_CHECKING:
    import pytest

    from tests.integration.graph_db.title_store_support import Store

LOGGER = logging.getLogger("sweep-containers")
TRASHED = "SWEEPTRASHED"
GONE = "SWEEPGONE"
# Never a node: ids shaped like one of another collection name nothing either.
JUNK = ["records/P1", "' OR 1=1 --", "P1 "]


class NodeStub:
    """Node's routes over one org's answers: what they read, what their journal names, what was asked for before."""

    def __init__(self, read: list[str], *, unfinished: list[str] | None = None) -> None:
        self.read, self.unfinished = read, unfinished or []
        self.redacted: list[str] = []
        self.withdrawn: list[str] = []

    async def post(self, url: str, *, json: dict[str, Any], headers: dict[str, str]) -> tuple[int, Any]:
        path = url.removeprefix("http://node")
        if path == REDACT_PATH:
            self.redacted += json["recordIds"]
            return 200, {"citations": 0, "messages": len(json["recordIds"])}
        if path == tasks.REDACTED_PATH:
            asked = [r for r in json["recordIds"] if r in self.unfinished]
            return 200, {"redacted": asked, "requests": [{"recordId": r, "request": "sweep"} for r in asked], "cited": []}
        if path == tasks.WITHDRAW_PATH:
            self.withdrawn += [r["recordId"] for r in json["requests"]]
            return 200, {"withdrawn": len(json["requests"])}
        page = {
            tasks.READ_PATH: self.read,
            tasks.UNFINISHED_PATH: [] if json.get("finished") else self.unfinished,
            tasks.CITED_PATH: self.read if json.get("source") == "journal" else [],
        }[path]
        return 200, {"recordIds": page, "next": None}


def _config(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.setattr("app.services.janitor.node_call.nodejs_endpoint", AsyncMock(return_value="http://node"))
    monkeypatch.setattr("app.services.janitor.node_call.mint_service_token", lambda _secret, claims: claims["orgId"])
    config = AsyncMock()
    config.get_config.return_value = {"scopedJwtSecret": "secret"}
    config.list_keys_in_directory.return_value = []
    return config


async def _sweep(store: Store, node: NodeStub, config: AsyncMock) -> None:
    """Every batch of the task, for this org, as the operator command runs them."""
    task = tasks.ConversationRecordRedactionTask(node, only_org=store.org(ORG_A), redact_unasked=True)
    totals = await command.sweep(task, store.provider, config, LOGGER, max_batches=20)
    assert totals["finished"] and not totals["failed"], totals


async def check_only_what_the_store_holds_as_nothing_goes(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    world = build_spec_world()
    world.records[TRASHED] = {**_rec(TRASHED, ORG_A, "WEBPAGE", 3000, 3000), "deleted": True}
    await store.load(world)
    a = store.org(ORG_A)
    app, group = f"app-{a}", f"rg-{a}"
    config = _config(monkeypatch)
    try:
        node = NodeStub([app, group, P1, TRASHED, GONE, *JUNK], unfinished=[app, group, GONE])
        await _sweep(store, node, config)
        assert set(node.redacted) == {GONE, *JUNK}, node.redacted
        assert set(node.withdrawn) == {app, group}, node.withdrawn

        # Once a container is deleted nothing tells its id from a deleted record's.
        with store.scope(ORG_A):
            assert await store.provider.delete_nodes([group], CollectionNames.RECORD_GROUPS.value)
        later = NodeStub([app, group, P1])
        await _sweep(store, later, config)
        assert set(later.redacted) == {group}, later.redacted
    finally:
        await store.clear(world)
