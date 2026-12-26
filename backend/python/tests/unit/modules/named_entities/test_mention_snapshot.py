"""The kept ``mentionSnapshot`` writes a copy the same edges the owner got (prerequisite 4).

``write_snapshot`` (the follower's write by key, no resolver) and ``write`` (the owner's) go through the same
edge reconcile; the edge properties and value rows must agree except for the record they bind and timestamps.
"""

import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.named_entities import graph_writer
from app.modules.named_entities.domain.kinds import EntityKind
from app.modules.named_entities.domain.models import Mention, NamedEntity
from app.modules.named_entities.graph_writer import (
    NamedEntityGraphWriter,
    mention_snapshot,
)
from app.modules.named_entities.resolution import ResolvedEntity

ORG = "org-1"


def _entity(kind: EntityKind, name: str, key: str, blocks: tuple[int, ...] = (0, 3)) -> ResolvedEntity:
    entity = NamedEntity(
        kind=kind,
        display_name=name,
        norm_key=f"name:{kind.value}:{name.lower()}",
        mentions=[
            Mention(block_index=b, char_start=0, char_end=len(name), surface=name, extractor="agent") for b in blocks
        ],
    )
    return ResolvedEntity(entity=entity, graph_key=key)


class _Store:
    txn = "txn"

    def transaction(self, explicit: bool | None = None) -> "_Store":
        return self

    async def __aenter__(self) -> "_Store":
        return self

    async def __aexit__(self, *_a: object) -> bool:
        return False


def _graph() -> MagicMock:
    graph = MagicMock()
    graph.create_named_entities_if_absent = AsyncMock()
    graph.add_named_entity_aliases = AsyncMock()
    graph.replace_named_entity_values = AsyncMock()
    graph.clear_named_entity_persist_retry = AsyncMock(return_value=True)
    graph.is_named_entity_write_retryable = lambda _e: False
    return graph


class _Reconciler:
    calls: list[dict] = []

    def __init__(self, _logger: logging.Logger) -> None: ...

    async def reconcile(self, tx: object, **kwargs: object) -> None:
        type(self).calls.append(kwargs)


def _comparable(call: dict, record_id: str) -> dict:
    properties = {
        to: {k: v for k, v in props.items() if k != "updatedAtTimestamp"} for to, props in call["edge_properties"].items()
    }
    return {"new_tos": call["new_tos"], "properties": properties, "edge": call["edge_collection"],
            "update_existing": call["update_existing"], "label": call["label"], "from": call["record_from"].replace(record_id, "R")}


@pytest.mark.asyncio
async def test_a_snapshot_write_gives_the_copy_the_owners_edges() -> None:
    resolved = [
        _entity(EntityKind.ORGANIZATION, "Acme", "ne-acme"),
        _entity(EntityKind.PERSON, "Ada", "ne-ada", blocks=(1,)),
    ]
    _Reconciler.calls = []
    with patch.object(graph_writer, "EdgeReconciler", _Reconciler):
        owner_graph, copy_graph = _graph(), _graph()
        await NamedEntityGraphWriter(owner_graph, _Store()).write(ORG, "owner", resolved)
        snapshot = json.loads(json.dumps(mention_snapshot(ORG, resolved, 1)))  # plain JSON, as the state keeps it
        await NamedEntityGraphWriter(copy_graph, _Store()).write_snapshot(ORG, "copy", snapshot)
    owner_call, copy_call = _Reconciler.calls
    assert _comparable(owner_call, "owner") == _comparable(copy_call, "copy")
    assert owner_call["record_from"].endswith("owner") and copy_call["record_from"].endswith("copy")
    # The nodes the owner claimed are claimed again if a sweep took them; no resolver ran.
    assert {d["id"] for d in copy_graph.create_named_entities_if_absent.await_args.args[0]} == {"ne-acme", "ne-ada"}


@pytest.mark.asyncio
async def test_value_rows_are_bound_to_the_copy_by_a_key_of_its_own() -> None:
    from app.modules.named_entities.domain.values import PercentValue

    entity = NamedEntity(
        kind=EntityKind.PERCENTAGE, display_name="12%", norm_key="value:percent:12",
        mentions=[Mention(block_index=0, char_start=0, char_end=3, surface="12%", extractor="value")],
        value=PercentValue(value=12),
    )
    resolved = [ResolvedEntity(entity=entity, graph_key="unused")]
    graph = _graph()
    snapshot = json.loads(json.dumps(mention_snapshot(ORG, resolved, 1)))
    with patch.object(graph_writer, "EdgeReconciler", _Reconciler):
        await NamedEntityGraphWriter(graph, _Store()).write_snapshot(ORG, "copy-9", snapshot)
    values = graph.replace_named_entity_values.await_args.args[1]
    from app.modules.named_entities.keys import value_mention_key

    assert [v["recordId"] for v in values] == ["copy-9"]
    assert values[0]["id"] == value_mention_key("copy-9", values[0]["kind"], values[0]["normKey"])
    assert values[0]["id"] != value_mention_key("owner", values[0]["kind"], values[0]["normKey"])
    assert values[0]["numericValue"] == 12.0
