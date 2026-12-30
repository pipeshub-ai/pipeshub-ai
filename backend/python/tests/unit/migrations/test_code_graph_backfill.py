"""Repos indexed before the code graph, or by an older version of it, are re-indexed once (O-10)."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.local_repo.connector import LocalRepoConnector
from app.migrations import code_graph_backfill
from app.migrations.code_graph_backfill import (
    MIGRATION_FLAG_PREFIX,
    backfill_version,
    find_stale_repos,
    run_code_graph_backfill,
)
from app.modules.code_graph import version
from app.modules.code_graph.version import PARSER_VERSION
from tests.support.config_double import bridge_cas

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _backfill_on(monkeypatch) -> None:
    monkeypatch.setenv("CODE_GRAPH_BACKFILL", "true")


def _graph(records: list[dict], blocks: dict[str, tuple[int, int]]) -> MagicMock:
    """``blocks``: group -> (all blocks, blocks at the current version)."""
    graph = MagicMock()
    graph.get_org_apps = AsyncMock(return_value=[{"_key": "c-local"}])
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": "org"}])
    graph.get_documents_paginated = AsyncMock(return_value=records)

    async def count(collection, filters, in_filters=None) -> int:
        total, current = blocks.get(filters["recordGroupId"], (0, 0))
        if in_filters:      # the bumped languages' blocks: none here
            return 0
        return current if "parserVersion" in filters else total

    graph.count_nodes_by_filters = AsyncMock(side_effect=count)
    return graph


def _holds(row: dict, filters: dict, in_filters: dict | None) -> bool:
    return (all(row[k] == v for k, v in filters.items() if k in row)
            and all(row[k] in vs for k, vs in (in_filters or {}).items() if k in row))


# Block counts per code group: all blocks before and after, bumped languages at PARSER_VERSION, one per distinct own
# version, and PARSER_VERSION's.
_COUNTS = 4 + len({own for _, own in code_graph_backfill._bumped_languages()})


def _record(key: str, group: str, connector: str = "GitHub") -> dict:
    return {"_key": key, "orgId": "org", "connectorId": f"c-{group}",
            "connectorName": connector, "recordGroupId": group}


async def test_a_repo_without_blocks_or_with_old_blocks_is_stale() -> None:
    graph = _graph(
        [_record("r1", "never"), _record("r2", "old"), _record("r3", "mixed"), _record("r4", "ok")],
        {"old": (10, 0), "mixed": (10, 4), "ok": (10, 10)},
    )
    stale = await find_stale_repos(graph, "org")
    assert [s.record_group_id for s in stale] == ["mixed", "never", "old"]
    code_query, file_query = (c.kwargs["filters"] for c in graph.get_documents_paginated.await_args_list)
    assert code_query == {"orgId": "org", "recordType": "CODE_FILE", "indexingStatus": "COMPLETED"}
    # The Local Repository files text as FILE: read for a bumped language's newly parsed files (CG32), by each
    # instance's id (PostgreSQL then reads the connector's index, not the org's records again).
    assert file_query == {"orgId": "org", "recordType": "FILE", "connectorId": "c-local", "indexingStatus": "COMPLETED"}
    graph.get_org_apps.assert_awaited_once_with("org", active_only=False, app_type=LocalRepoConnector._connector_metadata["name"],
                                                raise_on_error=True)


async def test_each_stale_repo_is_asked_to_reindex_once_per_version() -> None:
    graph = _graph([_record("r1", "never", "GitHub Teams"), _record("r2", "ok")], {"ok": (5, 5)})
    kafka = MagicMock()
    kafka.publish_event = AsyncMock()
    config = MagicMock()
    config.get_config = AsyncMock(return_value=None)
    bridge_cas(config)
    config.set_config = AsyncMock(return_value=True)
    bridge_cas(config)

    assert await run_code_graph_backfill(config, graph, kafka, MagicMock(), pause_seconds=0) == 1
    topic, event = kafka.publish_event.await_args.args
    assert topic == "sync-events"
    assert event["eventType"] == "githubteams.reindex"
    assert event["payload"] == {"orgId": "org", "connectorId": "c-never", "connector": "githubteams",
                                "recordGroupId": "never", "depth": -1}
    # With a language bump live, the run also covers PARSER_VERSION's own, so both flags are set.
    keys = {f"{MIGRATION_FLAG_PREFIX}{backfill_version()}", f"{MIGRATION_FLAG_PREFIX}{PARSER_VERSION}"}
    assert {c.args[0]: c.args[1] for c in config.set_config.await_args_list} == {
        key: {"done": True, "repos": 1} for key in keys}

    config.get_config = AsyncMock(return_value={"done": True})
    bridge_cas(config)
    kafka.publish_event.reset_mock()
    assert await run_code_graph_backfill(config, graph, kafka, MagicMock(), pause_seconds=0) == 0
    kafka.publish_event.assert_not_awaited()


def _blocks_at(parser_version: str) -> MagicMock:
    """One repo whose blocks all carry ``parser_version`` and no bumped language; counts honour the filter."""
    graph = MagicMock()
    graph.get_org_apps = AsyncMock(return_value=[{"_key": "c-local"}])
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": "org"}])
    graph.get_documents_paginated = AsyncMock(return_value=[_record("r1", "repo")])

    async def count(collection, filters, in_filters=None) -> int:
        if "language" in filters or in_filters:
            return 0
        wanted = filters.get("parserVersion")
        return 0 if wanted is not None and wanted != parser_version else 10

    graph.count_nodes_by_filters = AsyncMock(side_effect=count)
    return graph


async def test_an_edge_rules_bump_reindexes_nothing(monkeypatch) -> None:
    monkeypatch.setattr(version, "EDGE_RULES_VERSION", "2099.01.01")
    assert await find_stale_repos(_blocks_at(PARSER_VERSION), "org") == []


async def test_a_parser_bump_marks_the_repo_stale(monkeypatch) -> None:
    graph = _blocks_at(PARSER_VERSION)
    monkeypatch.setattr(code_graph_backfill, "PARSER_VERSION", "2099.01.01")
    assert [s.record_group_id for s in await find_stale_repos(graph, "org")] == ["repo"]


def _repo_blocks(blocks: list[tuple[str, str]]) -> MagicMock:
    """One repo whose blocks are (language, parserVersion) pairs; counts honour every filter."""
    graph = MagicMock()
    graph.get_org_apps = AsyncMock(return_value=[{"_key": "c-local"}])
    graph.get_documents_paginated = AsyncMock(return_value=[_record("r1", "repo")])
    rows = [{"language": lang, "parserVersion": v} for lang, v in blocks]

    async def count(collection, filters, in_filters=None) -> int:
        return sum(_holds(row, filters, in_filters) for row in rows)

    graph.count_nodes_by_filters = AsyncMock(side_effect=count)
    return graph


async def test_a_language_bump_marks_only_repos_with_that_languages_old_blocks(monkeypatch) -> None:
    monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, "lua", "2099.01.01")
    others = [("python", PARSER_VERSION), ("ruby", version.parser_version_for("ruby"))]
    assert await find_stale_repos(_repo_blocks(others), "org") == [], "a bump leaves other languages alone"
    assert len(await find_stale_repos(_repo_blocks([*others, ("lua", PARSER_VERSION)]), "org")) == 1
    assert await find_stale_repos(_repo_blocks([*others, ("lua", "2099.01.01")]), "org") == []


async def test_a_language_bump_gets_its_own_completion_flag(monkeypatch) -> None:
    before = backfill_version()
    monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, "lua", "2099.01.01")
    assert backfill_version() != before and "+lua.2099.01.01" in backfill_version()
    monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, "lua", "2001.01.01")
    assert backfill_version() == before, "an outgrown bump changes nothing"


async def test_a_bump_equal_to_the_global_version_is_not_live(monkeypatch) -> None:
    before = backfill_version()
    monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, "lua", PARSER_VERSION)
    assert backfill_version() == before
    graph = _repo_blocks([("python", PARSER_VERSION)])
    await find_stale_repos(graph, "org")
    assert not [c for c in graph.count_nodes_by_filters.await_args_list
                if c.args[1].get("language") == "lua" or "lua" in (c.kwargs.get("in_filters") or {}).get("language", ())]


async def test_a_language_only_key_skips_repos_without_blocks_once_the_global_run_is_done(monkeypatch) -> None:
    """A repo with no blocks (text-only code, or indexed with the code graph off) gains nothing from a language bump."""
    monkeypatch.setitem(version.LANGUAGE_PARSER_VERSIONS, "lua", "2099.01.01")
    graph = _graph([_record("r1", "never"), _record("r2", "old")], {"old": (10, 0)})
    kafka = MagicMock()
    kafka.publish_event = AsyncMock()
    config = MagicMock()
    config.get_config = AsyncMock(side_effect=lambda key, **_: (
        {"done": True} if key == f"{MIGRATION_FLAG_PREFIX}{PARSER_VERSION}" else None))
    config.set_config = AsyncMock(return_value=True)
    bridge_cas(config)

    assert await run_code_graph_backfill(config, graph, kafka, MagicMock(), pause_seconds=0) == 1
    assert kafka.publish_event.await_args.args[1]["payload"]["recordGroupId"] == "old"
    config.set_config.assert_awaited_once_with(f"{MIGRATION_FLAG_PREFIX}{backfill_version()}",
                                               {"done": True, "repos": 1})
    assert [s.record_group_id for s in await find_stale_repos(graph, "org")] == ["never", "old"]


async def test_without_the_flag_nothing_is_reindexed(monkeypatch) -> None:
    """Off by default: re-indexing every repo on deploy is an admin's call."""
    monkeypatch.delenv("CODE_GRAPH_BACKFILL")
    graph = _graph([_record("r1", "never")], {})
    kafka = MagicMock()
    kafka.publish_event = AsyncMock()
    log = MagicMock()
    assert await run_code_graph_backfill(MagicMock(), graph, kafka, log, pause_seconds=0) == 0
    kafka.publish_event.assert_not_awaited()
    graph.get_documents_paginated.assert_not_awaited()
    assert "CODE_GRAPH_BACKFILL=true" in log.info.call_args.args[0]


async def test_the_kill_switch_skips_it_even_with_the_flag(monkeypatch) -> None:
    from app.modules.code_graph import enabled
    monkeypatch.setattr(enabled, "CODE_GRAPH_ENABLED", False)
    graph = _graph([_record("r1", "never")], {})
    kafka = MagicMock()
    kafka.publish_event = AsyncMock()
    assert await run_code_graph_backfill(MagicMock(), graph, kafka, MagicMock(), pause_seconds=0) == 0
    kafka.publish_event.assert_not_awaited()


async def test_each_org_is_read_and_asked_under_that_org() -> None:
    from app.core import org_context
    seen: list[tuple[str, str]] = []
    graph = MagicMock()
    graph.get_org_apps = AsyncMock(return_value=[{"_key": "c-local"}])
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": "o1"}, {"_key": "o2"}])

    async def page(**kwargs) -> list[dict]:
        org = kwargs["filters"]["orgId"]
        assert org == org_context.current_org_id()
        return [{**_record(f"r-{org}", f"g-{org}"), "orgId": org}]
    graph.get_documents_paginated = AsyncMock(side_effect=page)
    graph.count_nodes_by_filters = AsyncMock(return_value=0)
    kafka = MagicMock()

    async def publish(topic, event) -> None:
        seen.append((event["payload"]["recordGroupId"], org_context.current_org_id()))
    kafka.publish_event = AsyncMock(side_effect=publish)
    config = MagicMock()
    config.get_config = AsyncMock(return_value=None)
    config.set_config = AsyncMock(return_value=True)
    bridge_cas(config)

    assert await run_code_graph_backfill(config, graph, kafka, MagicMock(), pause_seconds=0) == 2
    assert seen == [("g-o1", "o1"), ("g-o2", "o2")]
    flags = [c.args[0] for c in config.set_config.await_args_list]
    assert flags.count(f"{MIGRATION_FLAG_PREFIX}{backfill_version()}") == 1


async def test_a_failed_org_leaves_the_flag_unset() -> None:
    graph = _graph([_record("r1", "never")], {})
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": "org"}, {"_key": "org-2"}])
    graph.get_documents_paginated = AsyncMock(side_effect=[[_record("r1", "never")], [], RuntimeError("down")])
    kafka = MagicMock()
    kafka.publish_event = AsyncMock()
    config = MagicMock()
    config.get_config = AsyncMock(return_value=None)
    config.set_config = AsyncMock(return_value=True)

    assert await run_code_graph_backfill(config, graph, kafka, MagicMock(), pause_seconds=0) == 1
    config.set_config.assert_not_awaited()


async def test_a_block_restamped_between_the_counts_never_hides_a_stale_one() -> None:
    """Indexing may move a ruby block from PARSER_VERSION to ruby's own version at any point of the scan: the repo's
    other, old block must still make it stale (review: counts read in an order that can only over-report)."""
    own = version.parser_version_for("ruby")
    assert own != PARSER_VERSION, "ruby carries a live bump"
    calls = _COUNTS
    for move_at in range(calls + 1):
        rows = [{"language": "ruby", "parserVersion": PARSER_VERSION}, {"language": "python", "parserVersion": "2000.1.1"}]
        seen = [0]

        async def count(collection, filters, in_filters=None, rows=rows, seen=seen, move_at=move_at) -> int:
            if seen[0] == move_at:
                rows[0]["parserVersion"] = own
            seen[0] += 1
            return sum(_holds(row, filters, in_filters) for row in rows)

        graph = MagicMock()
        graph.get_org_apps = AsyncMock(return_value=[{"_key": "c-local"}])
        graph.get_documents_paginated = AsyncMock(return_value=[_record("r1", "repo")])
        graph.count_nodes_by_filters = AsyncMock(side_effect=count)
        assert [s.record_group_id for s in await find_stale_repos(graph, "org")] == ["repo"], move_at


async def test_a_block_deleted_or_added_between_the_counts_never_hides_a_stale_one() -> None:
    """A current block deleted (a file re-indexed or removed), or a current one added, at any point of the scan: the
    repo's old block must still make it stale (review)."""
    own = version.parser_version_for("ruby")
    calls = _COUNTS
    for delete in (True, False):
        for change_at in range(calls + 1):
            rows = [{"language": "ruby", "parserVersion": own}, {"language": "python", "parserVersion": "2000.1.1"}]
            seen = [0]

            async def count(collection, filters, in_filters=None, rows=rows, seen=seen, change_at=change_at,
                            delete=delete) -> int:
                if seen[0] == change_at:
                    if delete:
                        rows.pop(0)
                    else:
                        rows.append({"language": "python", "parserVersion": PARSER_VERSION})
                seen[0] += 1
                return sum(_holds(row, filters, in_filters) for row in rows)

            graph = MagicMock()
            graph.get_org_apps = AsyncMock(return_value=[{"_key": "c-local"}])
            graph.get_documents_paginated = AsyncMock(return_value=[_record("r1", "repo")])
            graph.count_nodes_by_filters = AsyncMock(side_effect=count)
            assert [s.record_group_id for s in await find_stale_repos(graph, "org")] == ["repo"], (delete, change_at)


async def test_a_failed_save_of_the_runs_own_flag_is_retried_on_the_next_start() -> None:
    """The global flag is saved before the run's own: a failure then leaves the run's flag unset, so the next start
    runs again instead of returning on a done flag with the global one missing."""
    assert backfill_version() != PARSER_VERSION, "a language bump is live"
    own_key = f"{MIGRATION_FLAG_PREFIX}{backfill_version()}"
    graph = _graph([_record("r1", "never")], {})
    kafka = MagicMock()
    kafka.publish_event = AsyncMock()
    saved: dict[str, dict] = {}

    async def set_config(key, value, **_) -> bool:
        if key == own_key:
            raise RuntimeError("etcd down")
        saved[key] = value
        return True

    config = MagicMock()
    config.get_config = AsyncMock(side_effect=lambda key, **_: saved.get(key))
    config.set_config = AsyncMock(side_effect=set_config)
    bridge_cas(config)

    assert await run_code_graph_backfill(config, graph, kafka, MagicMock(), pause_seconds=0) == 1
    assert list(saved) == [f"{MIGRATION_FLAG_PREFIX}{PARSER_VERSION}"]
    # The next start runs (the repo without blocks is covered by the saved global flag) and saves its own flag again.
    config.set_config.reset_mock()
    assert await run_code_graph_backfill(config, graph, kafka, MagicMock(), pause_seconds=0) == 0
    assert [c.args[0] for c in config.set_config.await_args_list] == [own_key]
