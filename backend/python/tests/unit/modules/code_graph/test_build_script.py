"""The manual build script begins at the generation it was given and clears the debt it repaired."""
import argparse
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.code_graph.build_state import BuildState
from app.modules.code_graph.edge_builder import EdgeBuildResult
from app.scripts import build_code_graph_edges as script


@pytest.mark.asyncio
async def test_a_manual_build_passes_its_state_and_settles_with_the_skipped_files() -> None:
    fields = dict.fromkeys(BuildState._fields)
    fields.update(skipped=("old",), generation=4, selection=None, last_build=1)
    start = BuildState(**fields)
    store = MagicMock()
    store.begin = AsyncMock(return_value=start)
    store.persist_selection = AsyncMock()
    store.settle_built = AsyncMock(return_value=True)
    build = AsyncMock(return_value=EdgeBuildResult(skipped_files=[]))
    redis = MagicMock()
    redis.aclose = AsyncMock()
    args = argparse.Namespace(org_id="o", connector_id="c", record_group_id="g", dry_run=False, force=True, full=True)
    pending = MagicMock(keys=[], names=set())
    with patch.object(script, "BlobCodeFactsSource"), patch.object(script, "BlobStorage"), \
            patch.object(script, "redis_from_config_service", AsyncMock(return_value=redis)), \
            patch.object(script.edge_build_trigger, "acquire_build_lock", AsyncMock(return_value=("k", "tok"))), \
            patch.object(script.edge_build_trigger, "renew_build_lock_until_cancelled", AsyncMock()), \
            patch.object(script.edge_build_trigger, "release_build_lock", AsyncMock()), \
            patch.object(script.edge_build_trigger, "group_has_unfinished_records", AsyncMock(return_value=False)), \
            patch.object(script.deleted_files, "pending", AsyncMock(return_value=pending)), \
            patch.object(script.deleted_files, "forget", AsyncMock()), \
            patch.object(script, "BuildStateStore", return_value=store), patch.object(script, "build_repo_edges", build):
        assert await script._build(args, MagicMock(), MagicMock(disconnect=None)) == 0
    kwargs = build.call_args.kwargs
    assert kwargs["state"] is start, "the build must start at the generation begin allocated"
    await kwargs["persist_selection"](["r1"])
    store.persist_selection.assert_awaited_with("o", "c", "g", ["r1"], lease_token="tok")
    assert store.settle_built.call_args.kwargs["skipped"] == [], "an empty list is what clears the earlier debt"


@pytest.mark.asyncio
async def test_a_run_that_finds_nothing_new_still_retries_the_files_it_owes() -> None:
    fields = dict.fromkeys(BuildState._fields)
    fields.update(skipped=("owed",), generation=2, selection=None, last_build=1)
    start = BuildState(**fields)
    store = MagicMock()
    store.begin = AsyncMock(return_value=start)
    store.settle_built = AsyncMock(return_value=True)
    build = AsyncMock(return_value=EdgeBuildResult())
    redis = MagicMock()
    redis.aclose = AsyncMock()
    args = argparse.Namespace(org_id="o", connector_id="c", record_group_id="g", dry_run=False, force=True, full=False)
    with patch.object(script, "BlobCodeFactsSource"), patch.object(script, "BlobStorage"), \
            patch.object(script, "redis_from_config_service", AsyncMock(return_value=redis)), \
            patch.object(script.edge_build_trigger, "acquire_build_lock", AsyncMock(return_value=("k", "tok"))), \
            patch.object(script.edge_build_trigger, "renew_build_lock_until_cancelled", AsyncMock()), \
            patch.object(script.edge_build_trigger, "release_build_lock", AsyncMock()), \
            patch.object(script.edge_build_trigger, "group_has_unfinished_records", AsyncMock(return_value=False)), \
            patch.object(script.edge_build_trigger, "records_updated_since", AsyncMock(return_value=set())), \
            patch.object(script.deleted_files, "pending", AsyncMock(return_value=MagicMock(keys=[], names=set()))), \
            patch.object(script.deleted_files, "forget", AsyncMock()), \
            patch.object(script, "BuildStateStore", return_value=store), patch.object(script, "build_repo_edges", build):
        await script._build(args, MagicMock(), MagicMock(disconnect=None))
    build.assert_awaited()
