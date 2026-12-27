"""The start-up departments step: every org's departments every start, the relink of classified records once."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

from app.config.constants.arangodb import CollectionNames, DepartmentNames
from app.migrations.departments_migration import (
    RELINK_FLAG_KEY,
    run_departments_migration,
)
from app.services.graph_db.taxonomy import global_department_key

_LOG = logging.getLogger("departments-migration-test")


def _graph(*, departments: list[dict], relinked: int | Exception = 0, orgs: list[str] = ("org-1",)) -> MagicMock:
    graph = MagicMock()
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": o} for o in orgs])
    graph.get_nodes_by_filters = AsyncMock(return_value=departments)
    graph.batch_upsert_nodes = AsyncMock()
    graph.create_edges_if_absent = AsyncMock()
    graph.update_node = AsyncMock()
    graph.relink_classified_departments = AsyncMock(
        side_effect=relinked if isinstance(relinked, Exception) else None, return_value={"linked": relinked},
    )
    return graph


def _config(flag: dict | None) -> MagicMock:
    config = MagicMock()
    config.get_config = AsyncMock(return_value=flag)
    config.set_config = AsyncMock()
    return config


async def test_a_store_without_departments_gets_them_its_records_relinked_and_its_entity_pass_rerun() -> None:
    graph, config = _graph(departments=[], relinked=7), _config(None)

    result = await run_departments_migration(graph, config, _LOG)

    assert result == {"success": True, "created": len(DepartmentNames), "linked": 7}
    written = graph.batch_upsert_nodes.await_args.args[0]
    assert [(n["id"], n["departmentName"], n["orgId"]) for n in written] == [
        (global_department_key(d.value), d.value, None) for d in DepartmentNames
    ]
    graph.relink_classified_departments.assert_awaited_once_with("org-1")
    graph.update_node.assert_awaited_once_with("org-1", CollectionNames.ORGS.value, {"entityIndexState": None})
    assert config.set_config.await_args.args[0] == RELINK_FLAG_KEY


async def test_once_relinked_a_start_only_ensures_the_departments_and_reruns_nothing() -> None:
    present = [{"id": global_department_key(d.value), "departmentName": d.value} for d in DepartmentNames]
    graph, config = _graph(departments=present), _config({"done": True})

    assert await run_departments_migration(graph, config, _LOG) == {"success": True, "created": 0, "linked": 0}

    graph.batch_upsert_nodes.assert_not_awaited()
    graph.relink_classified_departments.assert_not_awaited()
    graph.update_node.assert_not_awaited()
    # written if absent: a link the org has keeps its timestamp
    assert graph.create_edges_if_absent.await_args.args[1] == CollectionNames.ORG_DEPARTMENT_RELATION.value
    config.set_config.assert_not_awaited()


async def test_a_store_that_never_lacked_departments_skips_the_relink_and_is_done() -> None:
    present = [{"id": "random-key", "departmentName": d.value} for d in DepartmentNames]
    graph, config = _graph(departments=present, relinked=NotImplementedError()), _config(None)

    assert await run_departments_migration(graph, config, _LOG) == {"success": True, "created": 0, "linked": 0}

    graph.batch_upsert_nodes.assert_not_awaited()      # an older store's random keys are kept, not doubled
    config.set_config.assert_awaited_once()


async def test_a_failed_relink_leaves_it_pending_and_still_reports_and_reruns_for_the_departments_written() -> None:
    graph, config = _graph(departments=[], relinked=RuntimeError("DeadlockDetected")), _config(None)

    result = await run_departments_migration(graph, config, _LOG)

    assert result == {"success": False, "error": "1 org(s) failed", "created": len(DepartmentNames), "linked": 0}
    graph.update_node.assert_awaited_once_with("org-1", CollectionNames.ORGS.value, {"entityIndexState": None})
    config.set_config.assert_not_awaited()


async def test_an_edge_left_for_a_running_classification_keeps_the_relink_from_being_flagged_done() -> None:
    graph, config = _graph(departments=[], relinked=2), _config(None)
    graph.relink_classified_departments = AsyncMock(return_value={"linked": 2, "pending": 1})

    result = await run_departments_migration(graph, config, _LOG)

    assert result == {"success": False, "error": "1 org(s) wait for a running classification", "created": len(DepartmentNames), "linked": 2}
    config.set_config.assert_not_awaited()      # the next run settles the edge, and flags the relink then


async def test_a_failed_org_list_is_a_failure_not_no_orgs() -> None:
    graph, config = _graph(departments=[]), _config(None)
    graph.get_all_orgs = AsyncMock(side_effect=RuntimeError("down"))

    assert (await run_departments_migration(graph, config, _LOG))["success"] is False
    config.set_config.assert_not_awaited()


async def test_a_failed_department_read_writes_nothing() -> None:
    graph, config = _graph(departments=[]), _config({"done": True})
    graph.get_nodes_by_filters = AsyncMock(side_effect=RuntimeError("down"))

    assert (await run_departments_migration(graph, config, _LOG))["success"] is False
    graph.batch_upsert_nodes.assert_not_awaited()


async def test_a_marker_clear_that_failed_after_the_relink_is_made_again_by_the_next_run() -> None:
    graph, config = _graph(departments=[], relinked=5), _config(None)
    graph.update_node = AsyncMock(side_effect=[RuntimeError("down"), None])

    assert (await run_departments_migration(graph, config, _LOG))["success"] is False
    graph.get_nodes_by_filters = AsyncMock(return_value=[{"id": global_department_key(d.value), "departmentName": d.value} for d in DepartmentNames])
    graph.relink_classified_departments = AsyncMock(return_value={"linked": 0})      # the edges are there: nothing left to link

    assert await run_departments_migration(graph, config, _LOG) == {"success": True, "created": 0, "linked": 0}
    assert graph.update_node.await_count == 2
    config.set_config.assert_awaited_once()


async def test_a_department_write_the_store_refused_fails_the_org_and_is_retried() -> None:
    """ArangoDB answers False for a write it refused part of: the org fails (the step is retried), nothing is linked or counted."""
    graph, config = _graph(departments=[], relinked=5), _config(None)
    graph.batch_upsert_nodes = AsyncMock(return_value=False)

    assert await run_departments_migration(graph, config, _LOG) == {
        "success": False, "error": "1 org(s) failed", "created": 0, "linked": 0}
    graph.create_edges_if_absent.assert_not_awaited()
    graph.relink_classified_departments.assert_not_awaited()
    config.set_config.assert_not_awaited()
