"""The stranded-record sweep reads the waiting records by keyset, connector by connector (N2): what it reads, what it does when a read fails, and the
guard that keeps the offset out of the recovery pass's jobs.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import tests.unit.test_indexing_main as base
from app.config.constants.arangodb import CollectionNames, ProgressStatus
from tests.unit.test_indexing_main import _run_stranded, _stranded_env, _sweep_graph


@pytest.fixture(autouse=True)
def _no_waiting_backfill(monkeypatch: pytest.MonkeyPatch) -> None:
    """These cases count the reads of the sweep itself: the marker backfill (its own file) reads pages too."""
    monkeypatch.setenv("STRANDED_WAITING_BACKFILL_PAGES", "0")


QUEUED = ProgressStatus.QUEUED.value
NOT_STARTED = ProgressStatus.NOT_STARTED.value


def _rows(connector: str, n: int, status: str = QUEUED) -> list[dict]:
    return [base.TestRepublishStrandedRecords._old_record(_key=f"{connector}-{i:04d}", connectorId=connector) for i in range(n)]


@pytest.mark.asyncio
async def test_each_active_connector_is_walked_page_by_page_after_the_last_key_and_no_record_is_read_by_offset() -> None:
    graph = _sweep_graph({QUEUED: _rows("a", 230) + _rows("b", 5), NOT_STARTED: _rows("c", 3)}, active_ids={"a", "b", "c"})
    with _stranded_env():
        await _run_stranded(graph, AsyncMock())
    calls = [(*c.args, c.kwargs["count_foreign"]) for c in graph.get_waiting_record_page.await_args_list]
    assert calls == [
        ("org-1", "a", QUEUED, None, 100, True), ("org-1", "a", QUEUED, "a-0099", 100, True), ("org-1", "a", QUEUED, "a-0199", 100, True),
        ("org-1", "b", QUEUED, None, 100, True), ("org-1", "c", QUEUED, None, 100, True),
        ("org-1", "a", NOT_STARTED, None, 100, True), ("org-1", "b", NOT_STARTED, None, 100, True), ("org-1", "c", NOT_STARTED, None, 100, True),
    ]
    assert not [c for c in graph.get_documents_paginated.await_args_list if c.args and c.args[0] == CollectionNames.RECORDS.value and c.kwargs.get("skip")], "an offset read"


@pytest.mark.asyncio
async def test_an_inactive_connector_is_not_read_at_all() -> None:
    graph = _sweep_graph({QUEUED: _rows("live", 3) + _rows("gone", 3)}, active_ids={"live"})
    producer = AsyncMock()
    with _stranded_env():
        await _run_stranded(graph, producer)
    assert {c.args[1] for c in graph.get_waiting_record_page.await_args_list} == {"live"}
    assert {c.kwargs["key"] for c in producer.send_event.await_args_list} <= {f"live-{i:04d}" for i in range(3)}


@pytest.mark.asyncio
async def test_a_page_that_cannot_be_read_ends_that_connectors_walk_and_sends_nothing_from_it_and_the_others_are_still_swept() -> None:
    graph = _sweep_graph({QUEUED: _rows("a", 150) + _rows("b", 3)}, active_ids={"a", "b"})
    served = graph.get_waiting_record_page.side_effect

    async def flaky(org_id, connector_id, status, after_key, limit, count_foreign=True) -> list[dict]:
        if connector_id == "a" and after_key:
            raise ConnectionError("the store went away")
        return await served(org_id, connector_id, status, after_key, limit, count_foreign)

    graph.get_waiting_record_page = AsyncMock(side_effect=flaky)
    producer, logger = AsyncMock(), MagicMock()
    with _stranded_env():
        await _run_stranded(graph, producer, logger=logger)
    sent = {c.kwargs["key"] for c in producer.send_event.await_args_list}
    assert sent == {f"a-{i:04d}" for i in range(100)} | {f"b-{i:04d}" for i in range(3)}, "the records of the page that failed were not sent, the rest were"
    assert [c.args[0] for c in logger.warning.call_args_list if "Could not read the" in c.args[0]] and sum("Could not read the" in c.args[0] for c in logger.warning.call_args_list) >= 1


@pytest.mark.asyncio
async def test_a_connector_list_that_cannot_be_read_fails_the_pass_it_is_not_nothing_waiting() -> None:
    graph = _sweep_graph({QUEUED: _rows("a", 3)}, active_ids={"a"})
    graph.get_org_apps = AsyncMock(side_effect=ConnectionError("down"))
    with _stranded_env(), pytest.raises(ConnectionError):
        await _run_stranded(graph, AsyncMock())
    assert graph.get_org_apps.await_args.kwargs["raise_on_error"] is True


@pytest.mark.asyncio
async def test_the_orgs_connectors_are_the_linked_apps_and_the_apps_whose_document_names_the_org_and_nobodys_are_not_walked() -> None:
    from app.indexing_main import org_connector_ids

    graph = AsyncMock()
    graph.get_org_apps = AsyncMock(return_value=[{"_key": "linked"}, {"id": "linked-too"}, {}])
    docs = [{"_key": "named-1"}, {"_key": "named-2"}, {"_key": "linked"}]

    async def paged(collection, limit=50, filters=None, sort_field=None, raise_on_error=False, after_key=None, **_) -> list[dict]:
        assert collection == CollectionNames.APPS.value and filters == {"orgId": "org-1"} and raise_on_error is True
        return [d for d in docs if d["_key"] > (after_key or "")][:limit]

    graph.get_documents_paginated = AsyncMock(side_effect=paged)
    assert await org_connector_ids(graph, "org-1", page_size=2) == ["linked", "linked-too", "named-1", "named-2"]
    assert graph.get_documents_paginated.await_count == 2, "the apps are paged by key too"


# ---- connectors that belong to no organisation (recovery never leaves their records stuck) --------------------------------------


@pytest.mark.asyncio
async def test_an_app_that_is_linked_to_no_org_and_names_none_is_still_swept_for_each_orgs_own_records() -> None:
    """A legacy app has no org link and no orgId, but its records name their org and are swept today (the loop asks the app document). Each org's walk
    visits it and reads only that org's records of it."""
    graph = _sweep_graph({QUEUED: _rows("legacy", 3)}, active_ids={"legacy"})
    graph.get_org_apps = AsyncMock(return_value=[])          # linked to nobody
    producer = AsyncMock()
    with _stranded_env():
        from app.indexing_main import _republish_stranded_records

        async def run_coordination(coro) -> object:
            return await coro

        sent = await _republish_stranded_records(
            graph_provider=graph, logger=MagicMock(), producer=producer, run_coordination=run_coordination, concurrency_manager=None,
            page_size=100, org_id="org-1", unowned_connectors=["legacy"],
        )
    assert sent == 3
    assert [c.args[:3] for c in graph.get_waiting_record_page.await_args_list if c.args[3] is None] == [("org-1", "legacy", QUEUED), ("org-1", "legacy", NOT_STARTED)]
    # without the list, the same world leaves them waiting: this is what the list is for
    graph2 = _sweep_graph({QUEUED: _rows("legacy", 3)}, active_ids={"legacy"})
    graph2.get_org_apps = AsyncMock(return_value=[])
    graph2.get_waiting_record_page.reset_mock()
    with _stranded_env():
        assert await _run_stranded(graph2, AsyncMock()) == 0


@pytest.mark.asyncio
async def test_the_unowned_connectors_are_every_app_that_no_org_owns() -> None:
    from app.indexing_main import unowned_connector_ids

    graph = AsyncMock()
    owned = {"org-1": [{"_key": "linked-1"}], "org-2": [{"_key": "linked-2"}]}
    graph.get_org_apps = AsyncMock(side_effect=lambda org_id, **_: owned[org_id])
    docs = {"org-1": [{"_key": "named-1"}], "org-2": []}
    every = ["legacy-a", "legacy-b", "linked-1", "linked-2", "named-1"]

    async def paged(collection, limit=50, filters=None, sort_field=None, raise_on_error=False, after_key=None, **_) -> list[dict]:
        assert collection == CollectionNames.APPS.value and raise_on_error is True
        if filters:
            return [d for d in docs[filters["orgId"]] if d["_key"] > (after_key or "")][:limit]
        return [{"_key": k} for k in every if k > (after_key or "")][:limit]

    graph.get_documents_paginated = AsyncMock(side_effect=paged)
    assert await unowned_connector_ids(graph, ["org-1", "org-2"], page_size=2) == ["legacy-a", "legacy-b"]


@pytest.mark.asyncio
async def test_a_failure_to_list_the_unowned_connectors_is_said_and_the_orgs_own_are_still_swept() -> None:
    from unittest.mock import patch

    from app.indexing_main import recover_in_progress_records
    from tests.unit.test_indexing_main import _graph_with_orgs, _make_container

    graph = _graph_with_orgs("org-a")
    graph.get_documents_paginated = AsyncMock(return_value=[])
    container = _make_container()
    logger = MagicMock()
    container.logger = MagicMock(return_value=logger)
    stranded = AsyncMock(return_value=0)
    with _stranded_env(), patch("app.indexing_main.unowned_connector_ids", AsyncMock(side_effect=ConnectionError("down"))), patch(
        "app.indexing_main._republish_stranded_records", stranded
    ):
        await recover_in_progress_records(container, graph)
    assert stranded.await_count == 1 and stranded.await_args.kwargs["unowned_connectors"] == []


@pytest.mark.asyncio
async def test_a_scan_whose_index_is_not_online_is_skipped_for_the_pass_without_a_warning_per_connector() -> None:
    from app.exceptions.graph_db_exceptions import GraphIndexNotReady

    graph = _sweep_graph({QUEUED: _rows("a", 5) + _rows("b", 5), NOT_STARTED: _rows("c", 2)}, active_ids={"a", "b", "c"})
    graph.get_waiting_record_page = AsyncMock(side_effect=GraphIndexNotReady("populating"))
    producer, logger = AsyncMock(), MagicMock()
    with _stranded_env():
        await _run_stranded(graph, producer, logger=logger)
    producer.send_event.assert_not_awaited()
    assert graph.get_waiting_record_page.await_count == 2, "one attempt per status walk, not one per connector"
    assert not [c for c in logger.warning.call_args_list if "Could not read the" in c.args[0]]


@pytest.mark.asyncio
async def test_a_stage_sweep_whose_index_is_not_online_waits_for_the_next_pass_without_a_warning() -> None:
    from unittest.mock import patch

    from app.exceptions.graph_db_exceptions import GraphIndexNotReady
    from app.indexing_main import _sweep_pipeline_stages

    runtime = MagicMock()
    runtime.coordinator.sweep = AsyncMock(side_effect=GraphIndexNotReady("populating"))
    logger = MagicMock()
    with patch("app.indexing_main._resolve_pipeline_runtime", AsyncMock(return_value=runtime)):
        assert await _sweep_pipeline_stages(MagicMock(), None, logger) == 0
    logger.warning.assert_not_called()
    logger.info.assert_not_called()


# ---- records of a connector that belongs to another org are counted and logged, never sent ---------------------------------------------------


def _foreign_page(rows: list[dict], foreign: int, rows_read: int, last_key: str | None) -> list[dict]:
    from app.services.graph_db.interface.graph_db_provider import WaitingRecordPage

    return WaitingRecordPage(rows, rows_read=rows_read, last_key=last_key, foreign_org_rows=foreign)


@pytest.mark.asyncio
async def test_waiting_records_of_another_org_are_counted_logged_once_and_never_sent_and_the_walk_continues_past_them() -> None:
    from app.indexing_main import FOREIGN_ORG_WAITING_RECORDS

    own = _rows("a", 3)
    pages = [
        _foreign_page(own[:2], foreign=98, rows_read=100, last_key="a-9999"),          # a full page of 100 rows read, 98 of them another org's
        _foreign_page([{**own[2], "_key": "a-9999b"}], foreign=2, rows_read=3, last_key="a-9999z"),            # the last page: its key is after the cursor
    ]
    graph = _sweep_graph({QUEUED: own}, active_ids={"a"})
    calls: list[str | None] = []

    async def serve(org_id, connector_id, status, after_key, limit, count_foreign=True) -> list[dict]:
        if status != QUEUED:
            return _foreign_page([], 0, 0, None)
        calls.append(after_key)
        return pages[len(calls) - 1]

    graph.get_waiting_record_page = AsyncMock(side_effect=serve)
    producer, logger = AsyncMock(), MagicMock()
    before = FOREIGN_ORG_WAITING_RECORDS._metric._value.get() if hasattr(FOREIGN_ORG_WAITING_RECORDS, "_metric") else None
    with _stranded_env():
        await _run_stranded(graph, producer, logger=logger)
    assert calls == [None, "a-9999"], "the cursor is the last row read, the other org's rows included"
    sent = {c.kwargs["key"] for c in producer.send_event.await_args_list}
    assert sent == {own[0]["_key"], own[1]["_key"], "a-9999b"}, "the foreign rows do not stop the owned ones after them"
    lines = [c for c in logger.warning.call_args_list if "belong to another organisation" in c.args[0]]
    assert len(lines) == 1 and lines[0].args[1] == 100, "one line per pass, with the count"
    if before is not None:
        assert FOREIGN_ORG_WAITING_RECORDS._metric._value.get() == before + 100


@pytest.mark.asyncio
async def test_a_pass_with_no_foreign_rows_says_nothing_about_them() -> None:
    graph = _sweep_graph({QUEUED: _rows("a", 3)}, active_ids={"a"})
    logger = MagicMock()
    with _stranded_env():
        await _run_stranded(graph, AsyncMock(), logger=logger)
    assert not [c for c in logger.warning.call_args_list if "belong to another organisation" in c.args[0]]


@pytest.mark.asyncio
async def test_a_connector_of_no_org_is_read_with_the_org_in_the_seek_and_its_other_orgs_rows_are_not_counted_as_foreign() -> None:
    """Every org walks the connectors that belong to no org, so another org's rows there are legitimately another org's. The walk asks the store
    not to count them (``count_foreign`` false); a connector the org owns is read counting, and a foreign row on it is a data inconsistency."""
    from app.indexing_main import _republish_stranded_records

    graph = _sweep_graph({QUEUED: _rows("legacy", 2) + _rows("own", 2)}, active_ids={"legacy", "own"})
    graph.get_org_apps = AsyncMock(return_value=[{"_key": "own"}])

    async def run_coordination(coro) -> object:
        return await coro

    with _stranded_env():
        await _republish_stranded_records(
            graph_provider=graph, logger=MagicMock(), producer=AsyncMock(), run_coordination=run_coordination, concurrency_manager=None,
            page_size=100, org_id="org-1", unowned_connectors=["legacy"],
        )
    counting = {c.args[1]: c.kwargs["count_foreign"] for c in graph.get_waiting_record_page.await_args_list}
    assert counting == {"legacy": False, "own": True}


@pytest.mark.asyncio
async def test_a_store_that_refuses_the_cross_org_app_scan_has_no_unowned_connector_and_is_not_an_error() -> None:
    from app.core.org_context import SystemContextNotAllowed
    from app.indexing_main import unowned_connector_ids

    graph = MagicMock()
    graph.get_org_apps = AsyncMock(return_value=[])
    graph.get_documents_paginated = AsyncMock(side_effect=SystemContextNotAllowed("refused"))
    assert await unowned_connector_ids(graph, [], 100) == []


@pytest.mark.asyncio
async def test_the_orgs_walk_reuses_the_connector_list_the_unowned_scan_made(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.indexing_main as module

    listed: list[str] = []
    real = module.org_connector_ids

    async def counting(graph_provider, org_id, page_size) -> list[str]:
        listed.append(org_id)
        return await real(graph_provider, org_id, page_size)

    monkeypatch.setattr(module, "org_connector_ids", counting)
    graph = _sweep_graph({QUEUED: _rows("a", 3)}, active_ids={"a"})
    graph.get_org_apps = AsyncMock(return_value=[{"_key": "a"}])
    owned: dict[str, list[str]] = {}
    await module.unowned_connector_ids(graph, ["org-1"], 100, owned)
    assert owned == {"org-1": ["a"]} and listed == ["org-1"]

    async def run_coordination(coro) -> object:
        return await coro

    with _stranded_env():
        await module._republish_stranded_records(
            graph_provider=graph, logger=MagicMock(), producer=AsyncMock(), run_coordination=run_coordination, concurrency_manager=None,
            page_size=100, org_id="org-1", owned_connectors=owned["org-1"],
        )
    assert listed == ["org-1"], "the org's walk reused the list the unowned scan made"


@pytest.mark.asyncio
async def test_a_recovery_scan_skipped_for_its_index_is_counted_every_time(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.indexing_main as module
    from app.exceptions.graph_db_exceptions import GraphIndexNotReady

    seen: list[tuple] = []
    monkeypatch.setattr(module.INDEX_NOT_READY_SKIPS, "inc", lambda *labels, value=1.0: seen.append(labels))
    graph = MagicMock()
    graph.get_virtual_record_mappings_page = AsyncMock(side_effect=GraphIndexNotReady("not online"))
    for _ in range(2):
        await module._sweep_orphaned_virtual_record_mappings(
            graph_provider=graph, pipeline=MagicMock(), logger=MagicMock(), page_size=10, org_id="org-1")
    assert seen == [("orphan_mappings",), ("orphan_mappings",)]


@pytest.mark.asyncio
async def test_a_stale_deferral_flag_goes_with_the_normal_resend_of_a_record_queued_again_after_its_wait() -> None:
    """The record carries deferralPending, but it was queued again after retryNotBefore, so the age rule sends it: the claim clears the flag, so the deferral seek stops reading it."""
    from app.indexing_main import _republish_stranded_records
    from tests.support.fake_record_graph import FakeRecordGraph

    now = 1_800_000_000_000
    graph = FakeRecordGraph()
    graph.add_queued("r1", "c1", now - 5 * 3_600_000, updatedAtTimestamp=now - 5 * 3_600_000, retryNotBefore=now - 8 * 3_600_000, deferralPending=True)
    producer = AsyncMock()

    async def run_coordination(coro):  # noqa: ANN202
        return await coro

    with patch("app.indexing_main.get_epoch_timestamp_in_ms", lambda: now), patch.dict("os.environ", {"STRANDED_RECORD_REPUBLISH_AFTER_SECONDS": "3600"}):
        await _republish_stranded_records(graph_provider=graph, logger=MagicMock(), producer=producer, run_coordination=run_coordination, concurrency_manager=None,
                                          page_size=10, org_id="org-1")
    assert producer.send_event.await_count == 1
    assert "deferralPending" not in graph.records["r1"] and graph.records["r1"]["republishCount"] == 1
