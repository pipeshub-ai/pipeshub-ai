"""Saving pin and include filters through the real routes (``PUT .../config`` and ``PUT .../config/filters-sync``), end to end.

The routes run unmodified, with a real GitHub Teams connector (built on the simulator and a real graph store) standing in
the container. The saved configuration is then handed to the harness and synced, so what the route wrote is what is applied:
the repository id and the qualified ref are written by the server, a typed ``#id`` is never trusted, a fork pull-request
ref and a nonexistent repository are refused with a 400 naming the entry, and the include and pin edits decide the next
sync the same way on both routes.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.connectors.api.router import (
    update_connector_instance_config,
    update_connector_instance_filters_sync_config,
)
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.registry.filters import SyncFilterKey
from tests.unit.connectors.api.test_router_update_config import (
    _build_config_service,
    _build_connector_registry,
    _build_container,
    _instance,
    _mock_request,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
_ROUTER = "app.connectors.api.router"


def _sync_values(repo, **entries: list[str]) -> dict[str, Any]:
    values: dict[str, Any] = {"repo_ids": {"operator": "in", "type": "select", "value": [repo.full_name]}}
    for key, value in entries.items():
        values[key] = {"operator": "in", "type": "list", "value": value}
    return {"filters": {"sync": {"values": values}}}


async def _save(
    world, route, body: dict[str, Any], *, existing: dict[str, Any] | None = None, seen: dict[str, Any] | None = None,
    set_config_error: Exception | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run one save route as the product does. Returns (config as stored, the updates sent to the registry)."""
    connector = world.connector or await world.start()
    config_service = _build_config_service(existing_config=existing or {"auth": {"connectorScope": "team"}})
    stored_config = existing or {"auth": {"connectorScope": "team"}}
    other = config_service.get_config.side_effect

    async def get_config(path: str, **kwargs: Any) -> Any:  # noqa: ANN401 - the helper answers only for its own connector id "conn1"
        if path == f"/services/connectors/{world.connector_id}/config":
            return stored_config
        return other(path, **kwargs)

    config_service.get_config = AsyncMock(side_effect=get_config)
    if set_config_error is not None:
        config_service.set_config = AsyncMock(side_effect=set_config_error)
    registry = _build_connector_registry()
    # The sync schema GitHub Teams declares: the save refuses pinned revisions and include paths on a connector that does not declare them.
    declared = [{"name": SyncFilterKey.PINNED_REVISIONS.value}, {"name": SyncFilterKey.INCLUDE_PATHS.value}]
    metadata = await registry.get_connector_metadata("GitHub Teams")
    metadata.setdefault("config", {}).setdefault("filters", {})["sync"] = {"schema": {"fields": declared}}
    if seen is not None:
        seen.update(config_service=config_service, registry=registry)  # for a test whose save raises, and so returns nothing
    container = _build_container(config_service, has_connectors_map=True, connectors_map={world.connector_id: connector})
    request = _mock_request(container=container, connector_registry=registry, is_admin=True, body=body)
    with patch(f"{_ROUTER}.get_validated_connector_instance", new_callable=AsyncMock, return_value=_instance(auth_type="NONE", connector_type="GitHub Teams")), \
         patch(f"{_ROUTER}.get_epoch_timestamp_in_ms", return_value=1), patch(f"{_ROUTER}._trim_connector_config", side_effect=lambda x: x):
        await route(world.connector_id, request, graph_provider=world.graph)
    stored = config_service.set_config.await_args.args[1]
    # The owed full sync is written first and the configuration metadata last: every write of the save counts, not only the last one.
    updates: dict[str, Any] = {}
    for call in registry.update_connector_instance.call_args_list:
        updates.update(call.kwargs["updates"])
    return stored, updates


@pytest.mark.parametrize("route", [update_connector_instance_filters_sync_config, update_connector_instance_config], ids=["filters-sync", "put-config"])
async def test_entries_are_canonicalised_and_applied_on_the_next_sync(world, org, route) -> None:
    gh, repo = world.gh, org["repo"]
    v1 = repo.head().sha
    gh.commit(repo, {"src/two.py": "two = 2\n", "lib/x.py": "x = 1\n"})

    stored, updates = await _save(world, route, _sync_values(repo, pinned_revisions=[f"{repo.full_name.upper()}@{v1}"], include_paths=[f"{repo.full_name}:src/"]))

    values = stored["filters"]["sync"]["values"]
    assert values["pinned_revisions"]["value"] == [f"{repo.full_name}#{repo.id}@{v1}"]  # no `~ref` typed: stored without one, the default branch is read at run time
    assert values["include_paths"]["value"] == [f"{repo.full_name}#{repo.id}:src/"]
    assert updates[ConnectorStateKeys.PENDING_FULL_SYNC] is True  # an include was added: the same rule on both routes

    world.config["filters"] = stored["filters"]  # what the route wrote is what the sync reads
    world.pending_full_sync = True
    await world.sync()
    assert set(await world.by_type("CODE_FILE")) == {f"/{repo.id}/blob/src/app.py"}  # v1's tree narrowed to src/


@pytest.mark.parametrize("route", [update_connector_instance_filters_sync_config, update_connector_instance_config], ids=["filters-sync", "put-config"])
async def test_a_pin_edit_alone_needs_no_full_sync(world, org, route) -> None:
    repo = org["repo"]
    tag_sha = repo.head().sha
    world.gh.tag(repo, "v1", tag_sha)
    first, _ = await _save(world, route, _sync_values(repo, pinned_revisions=[f"{repo.full_name}@v1"]))
    world.gh.tag(repo, "v2", tag_sha)
    _, updates = await _save(world, route, _sync_values(repo, pinned_revisions=[f"{repo.full_name}@v2"]), existing=first)
    assert ConnectorStateKeys.PENDING_FULL_SYNC not in updates


@pytest.mark.parametrize("route", [update_connector_instance_filters_sync_config, update_connector_instance_config], ids=["filters-sync", "put-config"])
async def test_a_configuration_write_that_fails_after_the_owed_sync_was_recorded_is_retried_with_the_same_body(world, org, route) -> None:
    """The marker is written first (so a refused write cannot leave filters with no sync owed); the save then fails, and the same body saved again must work."""
    repo = org["repo"]
    body = _sync_values(repo, include_paths=[f"{repo.full_name}:src/"])
    seen: dict[str, Any] = {}
    with pytest.raises(Exception) as failed:
        await _save(world, route, body, seen=seen, set_config_error=RuntimeError("config store down"))
    assert getattr(failed.value, "status_code", 500) == 500
    owed = [call.kwargs["updates"] for call in seen["registry"].update_connector_instance.call_args_list]
    assert any(u.get(ConnectorStateKeys.PENDING_FULL_SYNC) is True for u in owed), "the owed sync was recorded before the failed write"
    seen["config_service"].set_config.assert_awaited_once()

    stored, updates = await _save(world, route, body)  # the retry, with a store that works
    assert updates[ConnectorStateKeys.PENDING_FULL_SYNC] is True  # owed again: nothing relied on the first attempt's marker
    assert stored["filters"]["sync"]["values"]["include_paths"]["value"] == [f"{repo.full_name}#{repo.id}:src/"]


@pytest.mark.parametrize("route", [update_connector_instance_filters_sync_config, update_connector_instance_config], ids=["filters-sync", "put-config"])
@pytest.mark.parametrize(
    ("entry", "why"),
    [
        ("{repo}@{sha}~refs/pull/7/head", "refs/pull"),  # a fork's pull-request ref could contain a fork-only commit
        ("acme/does-not-exist@v1", "was not found"),
        ("{repo}#99999@v1", "not the id of"),  # a typed id is never trusted
        ("{repo}@{sha}~nope", "not a branch or tag"),
        ("{repo}@v1~main", "40-character"),
    ],
)
async def test_entries_that_name_nothing_real_are_refused_with_a_400_and_nothing_is_stored(world, org, route, entry: str, why: str) -> None:
    repo = org["repo"]
    sha = repo.head().sha
    world.gh.tag(repo, "v1", sha)
    seen: dict[str, Any] = {}
    with pytest.raises(HTTPException) as refused:
        await _save(world, route, _sync_values(repo, pinned_revisions=[entry.format(repo=repo.full_name, sha=sha)]), seen=seen)
    assert refused.value.status_code == 400 and why in refused.value.detail
    seen["config_service"].set_config.assert_not_awaited()  # a refused entry is never stored
    seen["registry"].update_connector_instance.assert_not_awaited()  # nor is a full sync owed for it


async def test_an_ambiguous_ref_name_must_be_written_qualified(world, org) -> None:
    gh, repo = world.gh, org["repo"]
    sha = repo.head().sha
    repo.branches["both"] = sha
    gh.tag(repo, "both", sha)
    with pytest.raises(HTTPException) as refused:
        await _save(world, update_connector_instance_config, _sync_values(repo, pinned_revisions=[f"{repo.full_name}@{sha}~both"]))
    assert "both a branch and a tag" in refused.value.detail
    stored, _ = await _save(world, update_connector_instance_config, _sync_values(repo, pinned_revisions=[f"{repo.full_name}@{sha}~refs/heads/both"]))
    assert stored["filters"]["sync"]["values"]["pinned_revisions"]["value"] == [f"{repo.full_name}#{repo.id}@{sha}~refs/heads/both"]
