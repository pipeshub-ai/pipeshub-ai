"""The model tier of entity resolution follows the org's AI mode (``knowledge``): off, unresolved names become new
nodes with no model call; on, the call is made as today."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.ai_mode.budget import STARTING_BUDGETS
from app.config.constants.arangodb import CollectionNames
from app.models.entities import EntityRecord, EntityType
from app.modules.entity_resolution import resolver as resolver_module
from app.modules.entity_resolution.models import MergeDecision, MergeDecisions
from app.modules.entity_resolution.normalizer import normalize_name
from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig, use_gate

TOPICS = CollectionNames.TOPICS.value



async def _seed_winner(fake_graph, fake_store) -> None:
    await fake_store.upsert_entities_batch([
        EntityRecord(entity_id="k-bug", entity_type=EntityType.TOPIC, name="Bug bash testing", org_id="acme"),
    ])
    fake_graph.nodes[(TOPICS, "k-bug")] = {
        "name": "Bug bash testing", "normalizedName": normalize_name("Bug bash testing"), "orgId": "acme", "aliases": [],
    }


async def _merge(make_resolver, metadata_factory, ctx_factory) -> tuple[AsyncMock, object]:
    answer = MergeDecisions(decisions=[MergeDecision(i=0, same=True, target="k-bug")])
    invoke = AsyncMock(return_value=answer)
    with patch.object(resolver_module, "invoke_with_structured_output_and_reflection", invoke), \
         patch.object(resolver_module, "get_llm_for_role", AsyncMock(return_value=(MagicMock(), {}))):
        resolution = await make_resolver().resolve(
            ctx_factory("r1", "acme", metadata_factory(topics=["Bug bash testing session"]))
        )
    return invoke, resolution


async def test_knowledge_off_makes_no_model_call(make_resolver, fake_graph, fake_store, metadata_factory, ctx_factory) -> None:
    await _seed_winner(fake_graph, fake_store)
    use_gate(FakeAiConfig("gpu_small"))
    invoke, resolution = await _merge(make_resolver, metadata_factory, ctx_factory)
    invoke.assert_not_awaited()
    assert resolution.stats.model_calls == 0


async def test_knowledge_on_in_a_private_mode_calls_the_model(
    make_resolver, fake_graph, fake_store, metadata_factory, ctx_factory,
) -> None:
    """The merge call's own 60 s bound is already inside every Private mode's call budget, so it is kept."""
    await _seed_winner(fake_graph, fake_store)
    use_gate(FakeAiConfig("gpu_small", overrides={"indexing.knowledge": True}))
    invoke, _ = await _merge(make_resolver, metadata_factory, ctx_factory)
    assert invoke.await_args.kwargs["call_timeout"] <= min(b.call_timeout_s or 1e9 for b in STARTING_BUDGETS.values())


@pytest.mark.parametrize("mode", ["no gate", None, "cloud", "gpu_large"])
async def test_cloud_merge_call_is_unchanged(mode, make_resolver, fake_graph, fake_store, metadata_factory, ctx_factory) -> None:
    await _seed_winner(fake_graph, fake_store)
    if mode != "no gate":
        use_gate(FakeAiConfig(mode))
    invoke, resolution = await _merge(make_resolver, metadata_factory, ctx_factory)
    assert invoke.await_args.kwargs["call_timeout"] == resolver_module.MERGE_CALL_TIMEOUT_SECONDS
    assert resolution.entries[(TOPICS, "bug bash testing")].key == "k-bug"
