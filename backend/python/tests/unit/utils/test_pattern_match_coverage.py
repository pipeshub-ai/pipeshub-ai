"""An exact-text search cut short by a limit must say so.

Every limit below used to return what had been found with nothing but a log
line, so the tool result read as if the whole store had been searched.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.graph_db.interface.graph_db_provider import AccessibleContainers
from app.utils.pattern_match import (
    PatternMatchCoverage,
    await_pattern_match,
    render_pattern_match_coverage_note,
    run_pattern_match,
    run_pattern_match_with_llm_grep,
)


def _storage(find_records: AsyncMock) -> MagicMock:
    storage = MagicMock()
    storage.find_records = find_records
    return storage


async def _run(find_records: AsyncMock, connector_ids: list[str], **kwargs) -> PatternMatchCoverage:
    coverage = PatternMatchCoverage()
    with patch("app.utils.pattern_match.StoragePatternMatch", return_value=_storage(find_records)):
        await run_pattern_match(
            config_service=AsyncMock(), org_id="org-1", user_id="user-1",
            graph_provider=AsyncMock(), command='grep -rci "p99" .',
            connector_ids=connector_ids, logger_instance=MagicMock(),
            coverage=coverage, **kwargs,
        )
    return coverage


def _found(records: list[dict], **extra) -> tuple[bool, str]:
    return True, json.dumps({"records": records, "total_found": len(records), **extra})


class TestRunPatternMatchCoverage:
    @pytest.mark.asyncio
    async def test_a_grep_that_timed_out_is_not_read_as_no_match(self) -> None:
        find = AsyncMock(side_effect=[
            _found([{"virtual_record_id": "vr-1"}]),
            (False, "Error: command timed out after 30s"),
        ])

        coverage = await _run(find, ["fast", "slow"])

        assert coverage.sources == {"fast", "slow"}
        assert coverage.timed_out == {"slow"}
        note = render_pattern_match_coverage_note(coverage)
        assert "searched 1 of 2 sources in full" in note
        assert "1 source(s) hit the time limit" in note

    @pytest.mark.asyncio
    async def test_a_connector_cut_off_by_its_own_timeout_is_marked(self) -> None:
        async def _find(**kwargs: object) -> tuple[bool, str]:
            if kwargs["connector_id"] == "slow":
                await asyncio.sleep(3600)
            return _found([])

        coverage = await _run(AsyncMock(side_effect=_find), ["fast", "slow"], timeout=0.05)

        assert coverage.timed_out == {"slow"}
        assert not coverage.complete

    @pytest.mark.asyncio
    async def test_a_failed_grep_is_marked(self) -> None:
        coverage = await _run(AsyncMock(return_value=(False, "Command failed (exit 2). Its output is withheld.")), ["c1"])

        assert coverage.failed == {"c1"}
        assert "1 source(s) could not be searched" in render_pattern_match_coverage_note(coverage)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stored", [True, False])
    async def test_a_source_with_nothing_stored_was_searched_unless_the_storage_folder_is_gone(self, tmp_path, stored) -> None:
        root = tmp_path / "mount"
        if stored:
            root.mkdir()
        config = AsyncMock()
        config.get_config = AsyncMock(return_value={"storageType": "local", "mountName": "PipesHub"})
        coverage = PatternMatchCoverage()
        with patch("app.agents.actions.storage_search.storage_search._resolve_mount_root", return_value=str(root)):
            await run_pattern_match(
                config_service=config, org_id="org-1", user_id="user-1", graph_provider=AsyncMock(),
                command='grep -rci "p99" .', connector_ids=["empty"], logger_instance=MagicMock(), coverage=coverage,
            )

        assert coverage.complete is stored
        assert coverage.failed == (set() if stored else {"empty"})

    @pytest.mark.asyncio
    async def test_a_search_out_of_time_keeps_the_batches_that_finished(self) -> None:
        async def batches(*_a: object, **_k: object) -> AsyncIterator[dict[str, list[dict[str, str]]]]:
            yield {"done": [{"virtual_record_id": "vr-1", "matched_terms": "1", "match_count": "2"}]}
            await asyncio.sleep(3600)

        storage = _storage(AsyncMock(return_value=_found([])))
        storage.find_readable_records = batches
        storage._resolve_connector_path = AsyncMock(return_value=("/records", None))
        found: dict = {}
        coverage = PatternMatchCoverage()
        kwargs = {**_llm_grep_kwargs(), "filters": {"apps": ["done", "slow"]}}
        with patch("app.utils.pattern_match.StoragePatternMatch", return_value=storage):
            task = asyncio.create_task(run_pattern_match_with_llm_grep(
                **kwargs, commands=['grep -rci "p99" .'], readable_only=True, found=found, coverage=coverage,
            ))
            kept = await await_pattern_match(task, MagicMock(), wait_budget=0.3, found_so_far=found, coverage=coverage)

        assert [r["virtual_record_id"] for r in kept] == ["vr-1"]
        note = render_pattern_match_coverage_note(coverage)
        assert "searched 1 of 2 sources in full" in note and "Exact-text search incomplete" in note

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reply", [
        _found([{"virtual_record_id": "vr-1"}], total_found=25),
        _found([{"virtual_record_id": "vr-1"}], output_truncated=True),
        (True, json.dumps({"records": [], "total_found": 0, "output_truncated": True})),
    ])
    async def test_more_matches_than_were_listed_is_marked(self, reply) -> None:
        coverage = await _run(AsyncMock(return_value=reply), ["c1"])

        assert coverage.capped == {"c1"}
        assert "matched more than could be listed" in render_pattern_match_coverage_note(coverage)

    def test_it_can_say_what_it_did_not_reach_without_numbers(self) -> None:
        coverage = PatternMatchCoverage()
        coverage.sources, coverage.timed_out = {"c1", "c2", "c3", "c4"}, {"c1"}
        coverage.failed, coverage.capped = {"c1", "c2"}, {"c3"}
        counted = render_pattern_match_coverage_note(coverage)
        assert "searched 2 of 4 sources in full; 1 source(s) hit the time limit; 1 source(s) could not" in counted
        plain = render_pattern_match_coverage_note(coverage, say_how_many=False)
        assert "some sources hit the time limit; some sources could not be searched this time; some sources matched more" in plain
        assert not any(c.isdigit() for c in plain)

    @pytest.mark.asyncio
    async def test_the_grep_is_bounded_by_bytes_not_a_line_cut(self) -> None:
        # find_records refuses a head cut, so the output is bounded by its byte caps,
        # whose truncation marker is what reports a cut-short search.
        find = AsyncMock(return_value=_found([]))

        await _run(find, ["c1"])

        kwargs = find.await_args.kwargs
        assert "max_output_lines" not in kwargs
        assert kwargs["max_stdout_bytes"] > 0 and kwargs["max_output_chars"] > 0

    @pytest.mark.asyncio
    async def test_a_search_that_covered_everything_adds_no_note(self) -> None:
        coverage = await _run(AsyncMock(return_value=_found([{"virtual_record_id": "vr-1"}])), ["c1", "c2"])

        assert coverage.complete
        assert render_pattern_match_coverage_note(coverage) == ""


def _llm_grep_kwargs() -> dict:
    config_service = AsyncMock()
    config_service.get_config = AsyncMock(return_value={"storageType": "local"})
    return {
        "query": "p99 latency regression after the cache change", "config_service": config_service,
        "org_id": "org-1", "user_id": "user-1", "graph_provider": AsyncMock(), "filters": None,
        "logger_instance": MagicMock(),
    }


class TestWholeSearchCutShort:
    @pytest.mark.asyncio
    async def test_the_total_budget_running_out_is_marked(self) -> None:
        async def _hang(**_kwargs: object) -> list:
            await asyncio.sleep(3600)
            return []

        coverage = PatternMatchCoverage()
        with patch("app.utils.pattern_match._PATTERN_MATCH_TOTAL_BUDGET", 0.05), \
                patch("app.utils.pattern_match.execute_pattern_match_pipeline", side_effect=_hang):
            await run_pattern_match_with_llm_grep(**_llm_grep_kwargs(), llm=None, coverage=coverage)

        assert coverage.stopped is not None
        assert "time limit" in render_pattern_match_coverage_note(coverage)

    @pytest.mark.asyncio
    async def test_a_cancelled_run_marks_the_connectors_it_never_finished(self) -> None:
        async def _find(**_kwargs: object) -> tuple[bool, str]:
            await asyncio.sleep(3600)
            return _found([])

        coverage = PatternMatchCoverage()
        with patch("app.utils.pattern_match.StoragePatternMatch", return_value=_storage(AsyncMock(side_effect=_find))):
            task = asyncio.create_task(run_pattern_match(
                config_service=AsyncMock(), org_id="org-1", user_id="user-1",
                graph_provider=AsyncMock(), command='grep -rci "p99" .',
                connector_ids=["c1"], logger_instance=MagicMock(), coverage=coverage,
            ))
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        assert coverage.timed_out == {"c1"}

    @pytest.mark.asyncio
    async def test_a_short_wait_that_stops_early_is_marked(self) -> None:
        async def _slow() -> list:
            await asyncio.sleep(3600)
            return []

        coverage = PatternMatchCoverage()
        task = asyncio.create_task(_slow())
        result = await await_pattern_match(
            task, MagicMock(), wait_budget=0.05, found_so_far={"vr": {"virtual_record_id": "vr"}},
            coverage=coverage,
        )

        assert result == [{"virtual_record_id": "vr"}]
        assert "stopped waiting" in render_pattern_match_coverage_note(coverage)

    @pytest.mark.asyncio
    async def test_a_failed_task_is_marked(self) -> None:
        async def _boom() -> list:
            raise RuntimeError("grep blew up")

        coverage = PatternMatchCoverage()
        assert await await_pattern_match(asyncio.create_task(_boom()), MagicMock(), coverage=coverage) == []
        assert coverage.stopped == "it failed before it finished"


class TestMergeCap:
    """Each command can stay under its own cap while all of them together pass
    the merge's, which then drops records."""

    @staticmethod
    async def _merge(
        raw: list[dict], coverage: PatternMatchCoverage, readable: "set[str] | None" = None, **kwargs,
    ) -> None:
        """*readable* are the records the caller may read; all of them by default."""
        from app.utils.pattern_match import merge_pattern_match_results

        graph = AsyncMock()
        allowed = {r["virtual_record_id"] for r in raw} if readable is None else readable
        graph.filter_accessible_virtual_record_ids = AsyncMock(
            side_effect=lambda vrids, *a, **k: {v: f"rec-{v}" for v in vrids if v in allowed},
        )
        graph.get_records_by_record_ids = AsyncMock(side_effect=lambda record_ids, org_id: [
            {"_key": r, "indexingStatus": "COMPLETED", "recordName": r} for r in record_ids
        ])
        await merge_pattern_match_results(
            raw_records=raw, virtual_record_id_to_result={}, user_id="u1", org_id="o1",
            blob_store=AsyncMock(), graph_provider=graph, is_multimodal_llm=False,
            logger_instance=MagicMock(), coverage=coverage, **kwargs,
        )

    @pytest.mark.asyncio
    async def test_records_dropped_by_the_merge_cap_are_reported(self) -> None:
        coverage = PatternMatchCoverage()
        raw = [{"virtual_record_id": f"vr-a{i}"} for i in range(40)] + [{"virtual_record_id": f"vr-b{i}"} for i in range(40)]

        await self._merge(raw, coverage)

        assert coverage.records_truncated
        assert "more records matched than are listed" in render_pattern_match_coverage_note(coverage)

    @pytest.mark.asyncio
    async def test_records_the_caller_cannot_read_never_count_towards_the_cap(self) -> None:
        raw = [{"virtual_record_id": f"vr-{i}"} for i in range(80)]
        for readable in ({"vr-0"}, {"vr-0", "vr-79"}):
            coverage = PatternMatchCoverage()
            await self._merge(raw, coverage, readable=readable)
            assert coverage.complete
            assert render_pattern_match_coverage_note(coverage) == ""

    @pytest.mark.asyncio
    async def test_records_within_the_cap_leave_the_search_complete(self) -> None:
        coverage = PatternMatchCoverage()

        await self._merge([{"virtual_record_id": f"vr-{i}"} for i in range(50)], coverage)

        assert coverage.complete


class TestUnreachedSourceIsNotAnAccessProblem:
    """A source the exact-text check did not finish was reported
    as 'could not be searched', which the model told the user as their collection
    being unavailable and asked them to restore access."""

    def test_timed_out_source_tells_the_model_not_to_blame_access(self) -> None:
        coverage = PatternMatchCoverage(sources={"c1"})
        coverage.timed_out.add("c1")
        note = render_pattern_match_coverage_note(coverage)
        assert "not an access problem" in note
        assert "restore access" in note

    def test_a_source_that_failed_otherwise_gets_no_access_promise(self) -> None:
        # It may have failed its access check, so the note must not say access is fine.
        coverage = PatternMatchCoverage(sources={"c1"})
        coverage.failed.add("c1")
        note = render_pattern_match_coverage_note(coverage)
        assert "could not be searched" in note
        assert "access problem" not in note

    def test_a_timed_out_source_next_to_a_failed_one_keeps_the_note(self) -> None:
        coverage = PatternMatchCoverage(sources={"c1", "c2"})
        coverage.timed_out.add("c1")
        coverage.failed.add("c2")
        assert "hit the time limit is a limit of this search run" in render_pattern_match_coverage_note(coverage)

    def test_only_capped_results_add_no_access_note(self) -> None:
        coverage = PatternMatchCoverage(sources={"c1"})
        coverage.capped.add("c1")
        assert "access problem" not in render_pattern_match_coverage_note(coverage)


class TestCoverageCountsOnlyTheCallersSources:
    """An unscoped search greps every collection of the org; hits the caller cannot read are dropped later. The note
    counts only the sources the caller may search: one they cannot reach (another person's private collection) is
    neither counted nor reported unsearched, so the caller is not told of sources that are not theirs."""

    @staticmethod
    async def _run(
        find_records: AsyncMock, connector_ids: list[str], containers: object, group_rows: list[dict] | None = None,
    ) -> PatternMatchCoverage:
        graph = AsyncMock()
        graph.get_accessible_containers = AsyncMock(return_value=containers)
        graph.get_nodes_by_field_in = AsyncMock(return_value=group_rows or [])
        coverage = PatternMatchCoverage()
        with patch("app.utils.pattern_match.StoragePatternMatch", return_value=_storage(find_records)):
            await run_pattern_match(
                config_service=AsyncMock(), org_id="org-1", user_id="user-1",
                graph_provider=graph, command='grep -rci "p99" .',
                connector_ids=connector_ids, logger_instance=MagicMock(), coverage=coverage,
            )
        return coverage

    @staticmethod
    def _by_connector(replies: dict[str, tuple[bool, str]]) -> AsyncMock:
        async def _find(**kwargs: object) -> tuple[bool, str]:
            return replies[str(kwargs["connector_id"])]
        return AsyncMock(side_effect=_find)

    @pytest.mark.asyncio
    async def test_a_source_the_caller_cannot_reach_is_not_counted(self) -> None:
        find = self._by_connector({
            "mine": _found([{"virtual_record_id": "vr-1"}]),
            "slow": (False, "Error: command timed out after 30s"),
            "theirs": (False, "Command failed (exit 2). Its output is withheld."),
        })
        coverage = await self._run(
            find, ["mine", "slow", "theirs"], AccessibleContainers(app_ids=frozenset({"mine", "slow"})),
        )

        assert coverage.sources == {"mine", "slow"}
        assert coverage.failed == set()
        note = render_pattern_match_coverage_note(coverage)
        assert "searched 1 of 2 sources in full" in note
        assert "could not be searched" not in note

    @pytest.mark.asyncio
    async def test_a_failure_only_where_the_caller_cannot_search_leaves_the_search_complete(self) -> None:
        find = self._by_connector({
            "mine": _found([]),
            "theirs": (False, "Command failed (exit 2). Its output is withheld."),
        })
        coverage = await self._run(find, ["mine", "theirs"], AccessibleContainers(app_ids=frozenset({"mine"})))

        assert coverage.complete
        assert render_pattern_match_coverage_note(coverage) == ""

    @pytest.mark.asyncio
    async def test_a_source_reached_through_one_of_its_groups_is_counted(self) -> None:
        find = self._by_connector({
            "team": (False, "Command failed (exit 2). Its output is withheld."),
            "theirs": (False, "Command failed (exit 2). Its output is withheld."),
        })
        coverage = await self._run(
            find, ["team", "theirs"], AccessibleContainers(record_group_ids_verify=frozenset({"rg-1"})),
            group_rows=[{"id": "rg-1", "connectorId": "team", "orgId": "org-1"}],
        )

        assert coverage.sources == {"team"}
        assert coverage.failed == {"team"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("containers", [
        "fallback",
        "direct",
        None,
    ])
    async def test_every_source_counts_when_the_callers_reach_cannot_be_told(self, containers: object) -> None:
        given = {
            "fallback": AccessibleContainers(fallback_reason="too_many_terms:9000"),
            # A record shared with the caller directly may sit in any connector.
            "direct": AccessibleContainers(app_ids=frozenset({"mine"}), direct_records={"vr-9": "r-9"}),
            None: None,
        }[containers]
        find = self._by_connector({
            "mine": _found([]),
            "theirs": (False, "Command failed (exit 2). Its output is withheld."),
        })
        coverage = await self._run(find, ["mine", "theirs"], given)

        assert coverage.sources == {"mine", "theirs"}
        assert coverage.failed == {"theirs"}
