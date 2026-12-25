"""The record index backfill command: it refuses on stores that cannot hold a record index before writing anything, and
does its work under the org it was given."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.containers import indexing
from app.core import org_context
from app.modules.indexing import vector_membership_backfill
from app.scripts import record_index_backfill as cli
from app.services.permissions import wiring


def _graph(*, serves: bool) -> MagicMock:
    graph = MagicMock()
    graph.serves = MagicMock(side_effect=lambda method: serves)
    graph.disconnect = AsyncMock()
    return graph


@pytest.fixture
def container(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    built = MagicMock()
    built.logger.return_value = logging.getLogger("record-index-backfill-cli")
    built.config_service.return_value.list_keys_in_directory = AsyncMock(return_value=[])
    monkeypatch.setattr(indexing.IndexingAppContainer, "init", MagicMock(return_value=built))
    monkeypatch.setattr(wiring, "register_scope_generation", AsyncMock())
    return built


def _pipeline(index: object) -> AsyncMock:
    pipeline = MagicMock()
    pipeline.vector_db_service.record_index.return_value = index
    return AsyncMock(return_value=pipeline)


async def _in_empty_context(argv: list[str]) -> int:
    return await asyncio.get_running_loop().create_task(cli._main(argv), context=contextvars.Context())


async def test_a_graph_store_without_record_query_rows_is_refused_before_anything_is_read(
    container: MagicMock, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    graph = _graph(serves=False)
    container.graph_provider = AsyncMock(return_value=graph)
    resolve = _pipeline(MagicMock())
    monkeypatch.setattr(vector_membership_backfill, "_resolve_indexing_pipeline", resolve)

    code = await _in_empty_context(["--org", "org-7", "--connector", "jira-1"])

    assert code == cli.EXIT_FAILED
    assert json.loads(capsys.readouterr().err) == {"error": "the graph store does not serve get_record_query_rows"}
    graph.serves.assert_called_with("get_record_query_rows")
    resolve.assert_not_awaited()
    graph.disconnect.assert_awaited_once()


async def test_a_vector_store_without_a_record_index_is_refused(
    container: MagicMock, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    container.graph_provider = AsyncMock(return_value=_graph(serves=True))
    monkeypatch.setattr(vector_membership_backfill, "_resolve_indexing_pipeline", _pipeline(None))

    code = await _in_empty_context(["--org", "org-7", "--connector", "jira-1"])

    assert code == cli.EXIT_FAILED
    assert json.loads(capsys.readouterr().err) == {"error": "the vector store has no record index"}


async def test_the_work_runs_under_the_org_given(container: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    container.graph_provider = AsyncMock(return_value=_graph(serves=True))
    monkeypatch.setattr(vector_membership_backfill, "_resolve_indexing_pipeline", _pipeline(MagicMock()))
    seen: list[tuple[str, list[str]]] = []

    async def work(job: object, org_id: str, connectors: list[str], *, restart: bool) -> int:
        seen.append((org_context.current_org_id(), connectors))
        return 0

    monkeypatch.setattr(cli, "backfill_connectors", work)

    assert await _in_empty_context(["--org", "org-7", "--connector", "jira-1", "--connector", "gh-2"]) == 0
    assert seen == [("org-7", ["jira-1", "gh-2"])]
    # a maintenance run's ACL_FILTER_MODE is not the deployment's: it must not record the default as switched on or off
    wiring.register_scope_generation.assert_awaited_once_with(container.config_service.return_value, container.logger.return_value,
                                                              serving_switch=False)


def test_help_runs_without_the_service() -> None:
    with pytest.raises(SystemExit) as done:
        cli.build_parser().parse_args(["--help"])
    assert done.value.code == 0
