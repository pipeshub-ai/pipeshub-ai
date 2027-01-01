"""Duplicate reconciliation (KG-51): the shared reconcile step, and the sweep
that retries a primary whose ``duplicateReconcilePending`` flag the record
handler could not clear, which otherwise waits for an event that may never
come."""
from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.indexing.duplicate_reconcile import (
    MAX_RECONCILE_ATTEMPTS,
    DuplicateReconciler,
    arm_pending_reconcile,
    clear_pending_reconcile,
    read_reconcile_token,
    retry_pending_duplicate_reconciles,
)
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_ATTEMPTS_FIELD as RECONCILE_ATTEMPTS_FIELD,
)
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_DUE_AT_FIELD as DUE_AT,
)
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_PENDING_FIELD,
)
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_TOKEN_FIELD as TOKEN,
)
from tests.support.log_capture import logged_line
from tests.support.platform_event_capture import event_calls

RECORDS = CollectionNames.RECORDS.value
NOW = 1_800_000_000_000
LOGGER = logging.getLogger("duplicate-reconcile-test")


class FakeGraph:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.siblings: dict[str, list[str]] = {}
        self.copy_ok: dict[str, bool] = {}
        self.updates: list[tuple[str, dict[str, Any]]] = []
        self.pending_queries: list[tuple[int, int]] = []
        self.mention_copies: list[tuple[str, str]] = []
        self.mention_copy_error: Exception | None = None
        self.read_errors: set[str] = set()

    async def copy_named_entity_mentions(self, source: str, target: str) -> int:
        if self.mention_copy_error is not None:
            raise self.mention_copy_error
        self.mention_copies.append((source, target))
        return 1

    async def get_records_by_virtual_record_id(self, vrid: str, **_kw: object) -> list[str]:
        return list(self.siblings.get(vrid, []))

    async def get_document(self, key: str, collection: str, **_kw: object) -> dict | None:
        if key in self.read_errors:
            raise ConnectionError("graph unavailable")
        doc = self.docs.get(key)
        return dict(doc) if doc is not None else None

    async def copy_document_relationships(self, source: str, target: str) -> bool:
        return self.copy_ok.get(target, True)

    async def update_node(self, key: str, collection: str, updates: dict) -> bool:
        self.updates.append((key, dict(updates)))
        self.docs[key].update(updates)
        return True

    async def update_node_fields_if_match(
        self, key: str, collection: str, updates: dict, expected: dict,
        transaction: str | None = None,
    ) -> bool:
        doc = self.docs.get(key)
        if doc is None or any(doc.get(f) != v for f, v in expected.items()):
            return False
        self.updates.append((key, dict(updates)))
        doc.update(updates)
        return True

    async def get_records_pending_duplicate_reconcile(
        self, due_before_ms: int, limit: int, transaction: str | None = None,
    ) -> list[dict]:
        self.pending_queries.append((due_before_ms, limit))
        rows = [
            {"_key": k, "orgId": d.get("orgId"), RECONCILE_ATTEMPTS_FIELD: d.get(RECONCILE_ATTEMPTS_FIELD), DUE_AT: d.get(DUE_AT),
             TOKEN: d.get(TOKEN)}
            for k, d in sorted(self.docs.items())
            if d.get(DUPLICATE_RECONCILE_PENDING_FIELD) is True
            and (d.get(DUE_AT) or 0) < due_before_ms
        ]
        return rows[:limit]


def _reconciler(graph: FakeGraph, sink_ok: bool | Exception = True,
                membership: AsyncMock | None = None) -> tuple[DuplicateReconciler, AsyncMock]:
    sink = AsyncMock()
    if isinstance(sink_ok, Exception):
        sink.sync_entities_for_duplicate = AsyncMock(side_effect=sink_ok)
    else:
        sink.sync_entities_for_duplicate = AsyncMock(return_value=sink_ok)
    return DuplicateReconciler(
        graph_provider=graph, sink=sink,
        sync_vector_membership=membership or AsyncMock(), logger=LOGGER,
    ), sink


def _group(graph: FakeGraph, *, primary: str = "p1", siblings: tuple[str, ...] = ("s1",),
           org: str = "org-1", **primary_fields: object) -> None:
    graph.docs[primary] = {"_key": primary, "orgId": org, "virtualRecordId": "vr1", **primary_fields}
    for sibling in siblings:
        graph.docs[sibling] = {"_key": sibling, "orgId": org, "virtualRecordId": "vr1"}
    graph.siblings["vr1"] = [primary, *siblings]


class TestReconciler:
    async def test_the_membership_sync_runs_for_the_records_org(self) -> None:
        """The retry sweep binds no org; the vector write must still name one."""
        from app.core import org_context

        graph = FakeGraph()
        _group(graph, org="org-7")
        seen: list[str] = []

        async def _sync(vrid: str) -> None:
            seen.append(org_context.current_org_id())

        reconciler, _ = _reconciler(graph, membership=_sync)
        assert await reconciler.reconcile("p1", "vr1") is True
        assert seen == ["org-7"]

    async def test_copies_and_syncs_every_sibling(self) -> None:
        graph = FakeGraph()
        _group(graph, siblings=("s1", "s2"))
        reconciler, sink = _reconciler(graph)
        assert await reconciler.reconcile("p1", "vr1") is True
        assert [c.args[0]["_key"] for c in sink.sync_entities_for_duplicate.await_args_list] == ["s1", "s2"]

    async def test_a_copy_left_waiting_for_first_use_takes_the_outcome(self) -> None:
        graph = FakeGraph()
        _group(graph, siblings=("s1", "s2", "s3"), extractionStatus="COMPLETED")
        graph.docs["s1"].update(indexingStatus="COMPLETED", extractionStatus="NOT_STARTED")
        graph.docs["s2"].update(indexingStatus="COMPLETED", extractionStatus="FAILED")
        graph.docs["s3"].update(indexingStatus="COMPLETED", extractionStatus="NOT_STARTED", orgId="org-2")
        reconciler, _ = _reconciler(graph)
        await reconciler.reconcile("p1", "vr1")
        assert ("s1", {"extractionStatus": "COMPLETED"}) in graph.updates
        assert graph.docs["s2"]["extractionStatus"] == "FAILED"
        assert graph.docs["s3"]["extractionStatus"] == "NOT_STARTED"

    async def test_a_failed_taxonomy_copy_leaves_the_copy_waiting(self) -> None:
        graph = FakeGraph()
        _group(graph, extractionStatus="COMPLETED")
        graph.docs["s1"].update(indexingStatus="COMPLETED", extractionStatus="NOT_STARTED")
        graph.copy_ok["s1"] = False
        reconciler, _ = _reconciler(graph)
        assert await reconciler.reconcile("p1", "vr1") is False
        assert graph.docs["s1"]["extractionStatus"] == "NOT_STARTED"

    async def test_a_copy_that_moved_to_a_new_revision_keeps_its_status(self) -> None:
        graph = FakeGraph()
        _group(graph, extractionStatus="COMPLETED")
        graph.docs["s1"].update(indexingStatus="COMPLETED", extractionStatus="NOT_STARTED", contentRev="r1")
        reconciler, _ = _reconciler(graph)
        original_get = graph.get_document

        async def moved_after_read(key: str, collection: str, **kw: object) -> dict | None:
            doc = await original_get(key, collection, **kw)
            if key == "s1":
                graph.docs["s1"]["contentRev"] = "r2"
            return doc

        graph.get_document = moved_after_read  # type: ignore[method-assign]
        assert await reconciler.reconcile("p1", "vr1") is False
        assert graph.docs["s1"]["extractionStatus"] == "NOT_STARTED"

    async def test_a_failed_read_fails_the_reconcile(self) -> None:
        graph = FakeGraph()
        _group(graph, extractionStatus="COMPLETED")
        graph.read_errors.add("s1")
        reconciler, _ = _reconciler(graph)
        assert await reconciler.reconcile("p1", "vr1") is False

    async def test_a_failed_primary_leaves_copies_for_its_next_try(self) -> None:
        graph = FakeGraph()
        _group(graph, extractionStatus="FAILED")
        graph.docs["s1"].update(indexingStatus="COMPLETED", extractionStatus="NOT_STARTED")
        reconciler, _ = _reconciler(graph)
        await reconciler.reconcile("p1", "vr1")
        assert graph.docs["s1"]["extractionStatus"] == "NOT_STARTED"

    async def test_a_primary_still_waiting_lends_no_outcome(self) -> None:
        graph = FakeGraph()
        _group(graph, extractionStatus="NOT_STARTED")
        graph.docs["s1"].update(indexingStatus="COMPLETED", extractionStatus="NOT_STARTED")
        reconciler, _ = _reconciler(graph)
        await reconciler.reconcile("p1", "vr1")
        assert graph.updates == []

    async def test_named_entity_mentions_follow_the_taxonomy_copy(self) -> None:
        graph = FakeGraph()
        _group(graph, siblings=("s1", "s2"))
        reconciler, _ = _reconciler(graph)
        assert await reconciler.reconcile("p1", "vr1") is True
        assert graph.mention_copies == [("p1", "s1"), ("p1", "s2")]

    async def test_a_sibling_of_another_org_gets_no_mentions(self) -> None:
        graph = FakeGraph()
        _group(graph, siblings=("s1", "other"))
        graph.docs["other"]["orgId"] = "org-2"
        reconciler, _ = _reconciler(graph)
        await reconciler.reconcile("p1", "vr1")
        assert graph.mention_copies == [("p1", "s1")]

    async def test_a_sibling_whose_taxonomy_copy_failed_gets_no_mentions(self) -> None:
        graph = FakeGraph()
        _group(graph)
        graph.copy_ok["s1"] = False
        reconciler, _ = _reconciler(graph)
        assert await reconciler.reconcile("p1", "vr1") is False
        assert graph.mention_copies == []

    async def test_a_failed_mention_copy_still_syncs_entities_and_stays_pending(self) -> None:
        graph = FakeGraph()
        _group(graph, siblings=("s1", "s2"))
        graph.mention_copy_error = RuntimeError("boom")
        reconciler, sink = _reconciler(graph)
        assert await reconciler.reconcile("p1", "vr1") is False
        assert sink.sync_entities_for_duplicate.await_count == 2

    async def test_a_failed_entity_sync_is_a_failed_reconcile(self) -> None:
        """The flag used to be cleared although the sibling had no entity points."""
        graph = FakeGraph()
        _group(graph)
        reconciler, _ = _reconciler(graph, sink_ok=False)
        assert await reconciler.reconcile("p1", "vr1") is False

    async def test_a_failed_copy_is_a_failed_reconcile(self) -> None:
        graph = FakeGraph()
        _group(graph, siblings=("s1", "s2"))
        graph.copy_ok["s1"] = False
        reconciler, sink = _reconciler(graph)
        assert await reconciler.reconcile("p1", "vr1") is False
        assert [c.args[0]["_key"] for c in sink.sync_entities_for_duplicate.await_args_list] == ["s2"]

    async def test_cross_org_sibling_is_skipped(self) -> None:
        graph = FakeGraph()
        _group(graph)
        graph.docs["x1"] = {"_key": "x1", "orgId": "org-2"}
        graph.siblings["vr1"].append("x1")
        reconciler, sink = _reconciler(graph)
        assert await reconciler.reconcile("p1", "vr1") is True
        assert [c.args[0]["_key"] for c in sink.sync_entities_for_duplicate.await_args_list] == ["s1"]

    @pytest.mark.parametrize("vrid", [None, ""])
    async def test_no_virtual_record_id_is_done(self, vrid: str | None) -> None:
        reconciler, _ = _reconciler(FakeGraph())
        assert await reconciler.reconcile("p1", vrid) is True

    async def test_errors_are_reported_not_raised(self) -> None:
        graph = FakeGraph()
        _group(graph)
        reconciler, _ = _reconciler(graph, membership=AsyncMock(side_effect=RuntimeError("down")))
        assert await reconciler.reconcile("p1", "vr1") is False


async def _sweep(graph: FakeGraph, reconciler: DuplicateReconciler) -> int:
    return await retry_pending_duplicate_reconciles(
        graph_provider=graph, reconciler=reconciler, logger=LOGGER, page_size=10,
        now_ms=lambda: NOW,
    )


def _pending(graph: FakeGraph, *, due: int | None = NOW - 1, **fields: object) -> None:
    _group(graph, **{
        DUPLICATE_RECONCILE_PENDING_FIELD: True, DUE_AT: due,
        "indexingStatus": "COMPLETED", **fields,
    })


class TestRetrySweep:
    async def test_due_primary_is_reconciled_and_cleared(self) -> None:
        graph = FakeGraph()
        _pending(graph)
        reconciler, _ = _reconciler(graph)
        assert await _sweep(graph, reconciler) == 1
        doc = graph.docs["p1"]
        assert doc[DUPLICATE_RECONCILE_PENDING_FIELD] is False
        assert doc[RECONCILE_ATTEMPTS_FIELD] == 0 and doc[DUE_AT] is None
        assert graph.pending_queries == [(NOW, 10)]

    async def test_each_row_is_followed_up_under_its_own_org_and_a_row_with_none_is_skipped(self) -> None:
        from app.core.org_context import current_org_id

        graph = FakeGraph()
        _pending(graph)
        graph.docs["p2"] = {**graph.docs["p1"], "_key": "p2", "orgId": "org-2"}
        graph.docs["p3"] = {**graph.docs["p1"], "_key": "p3", "orgId": None}
        seen: dict[str, str] = {}
        read = graph.get_document

        async def get_document(key, collection, **kw: object) -> dict | None:
            seen.setdefault(key, current_org_id())
            return await read(key, collection, **kw)

        graph.get_document = get_document  # type: ignore[method-assign]
        reconciler, _ = _reconciler(graph)
        await _sweep(graph, reconciler)
        assert (seen["p1"], seen["p2"], "p3" in seen) == (graph.docs["p1"]["orgId"], "org-2", False)      # p3 has no organisation: nothing ran for it

    async def test_rows_with_no_org_are_dropped_and_do_not_fill_the_page(self) -> None:
        """Skipped and left pending, a page of them would take every later pass's place and the rows behind them would never be read."""
        graph = FakeGraph()
        _pending(graph)
        for key in ("a1", "a2"):
            graph.docs[key] = {**graph.docs["p1"], "_key": key, "orgId": None}
        reconciler, _ = _reconciler(graph)

        async def sweep() -> int:
            return await retry_pending_duplicate_reconciles(
                graph_provider=graph, reconciler=reconciler, logger=LOGGER, page_size=2, now_ms=lambda: NOW,
            )

        assert await sweep() == 0                                      # the page held the two rows with no org
        assert graph.docs["a1"][DUPLICATE_RECONCILE_PENDING_FIELD] is False and graph.docs["a2"][DUPLICATE_RECONCILE_PENDING_FIELD] is False
        assert await sweep() == 1                                      # the row behind them is read now
        assert graph.docs["p1"][DUPLICATE_RECONCILE_PENDING_FIELD] is False

    @pytest.mark.parametrize("applied", [False, RuntimeError("write failed")])
    async def test_a_row_with_no_org_is_counted_as_dropped_only_once_its_flag_is_cleared(self, applied: object) -> None:

        graph = FakeGraph()
        _pending(graph)
        graph.docs["a1"] = {**graph.docs["p1"], "_key": "a1", "orgId": None}
        graph.update_node_fields_if_match = AsyncMock(side_effect=[applied] if isinstance(applied, Exception) else None, return_value=applied)  # type: ignore[method-assign]
        reconciler, _ = _reconciler(graph)
        with event_calls("recovery.org_pass.finished", "job", "outcome", "count") as counted:
            await _sweep(graph, reconciler)
        counted.assert_not_called()

    async def test_a_row_with_no_org_whose_flag_was_cleared_is_counted(self) -> None:

        graph = FakeGraph()
        _pending(graph)
        graph.docs["a1"] = {**graph.docs["p1"], "_key": "a1", "orgId": None}
        reconciler, _ = _reconciler(graph)
        with event_calls("recovery.org_pass.finished", "job", "outcome", "count") as counted:
            await _sweep(graph, reconciler)
        counted.assert_called_once_with("duplicate_reconcile", "no_org_row")

    async def test_not_yet_due_is_left_alone(self) -> None:
        graph = FakeGraph()
        _pending(graph, due=NOW + 1000)
        reconciler, sink = _reconciler(graph)
        assert await _sweep(graph, reconciler) == 0
        sink.sync_entities_for_duplicate.assert_not_awaited()

    async def test_takes_no_record_lease(self) -> None:
        """The consumer drops an event whose record lease it cannot get within
        seconds; a sweep holding it through a long reconcile would lose a real
        update or delete for the record."""
        import inspect

        from app.modules.indexing import duplicate_reconcile

        source = inspect.getsource(duplicate_reconcile)
        assert "try_acquire" not in source
        params = inspect.signature(duplicate_reconcile.retry_pending_duplicate_reconciles).parameters
        assert "concurrency_manager" not in params

    async def test_a_newer_promotion_keeps_its_flag(self) -> None:
        """A promotion during the reconcile re-arms the flag with a new due
        time; clearing it unconditionally would lose that promotion's copy."""
        graph = FakeGraph()
        _pending(graph)
        reconciler, sink = _reconciler(graph)

        async def _promoted_meanwhile(doc: dict) -> bool:
            graph.docs["p1"][DUE_AT] = NOW + 600_000
            return True

        sink.sync_entities_for_duplicate = AsyncMock(side_effect=_promoted_meanwhile)
        assert await _sweep(graph, reconciler) == 0
        assert graph.docs["p1"][DUPLICATE_RECONCILE_PENDING_FIELD] is True

    async def test_cleared_before_the_retry_is_skipped(self) -> None:
        graph = FakeGraph()
        _pending(graph)
        reconciler, sink = _reconciler(graph)
        real_get = graph.get_document

        async def _cleared(key: str, collection: str) -> dict | None:
            doc = await real_get(key, collection)
            if key == "p1" and doc is not None:
                doc[DUPLICATE_RECONCILE_PENDING_FIELD] = False
            return doc

        graph.get_document = _cleared
        assert await _sweep(graph, reconciler) == 0
        sink.sync_entities_for_duplicate.assert_not_awaited()

    async def test_primary_no_longer_indexed_is_cleared_without_copying(self) -> None:
        graph = FakeGraph()
        _pending(graph, indexingStatus="FAILED")
        reconciler, sink = _reconciler(graph)
        await _sweep(graph, reconciler)
        sink.sync_entities_for_duplicate.assert_not_awaited()
        assert graph.docs["p1"][DUPLICATE_RECONCILE_PENDING_FIELD] is False

    async def test_failures_back_off_then_give_up(self, caplog) -> None:
        graph = FakeGraph()
        _pending(graph)
        reconciler, _ = _reconciler(graph, sink_ok=False)
        dues = []
        for attempt in range(1, MAX_RECONCILE_ATTEMPTS):
            await _sweep(graph, reconciler)
            doc = graph.docs["p1"]
            assert doc[RECONCILE_ATTEMPTS_FIELD] == attempt
            assert doc[DUPLICATE_RECONCILE_PENDING_FIELD] is True
            dues.append(doc[DUE_AT])
            doc[DUE_AT] = NOW - 1  # time passes
        assert dues == sorted(dues) and dues[0] > NOW
        assert dues[1] - NOW == 2 * (dues[0] - NOW)
        with caplog.at_level(logging.WARNING, logger="duplicate-reconcile-test"):
            await _sweep(graph, reconciler)
        doc = graph.docs["p1"]
        assert doc[DUPLICATE_RECONCILE_PENDING_FIELD] is False
        assert doc[RECONCILE_ATTEMPTS_FIELD] == MAX_RECONCILE_ATTEMPTS
        # One record, healed when it is next indexed: a WARNING, not an alert.
        logged_line(caplog.records, logging.WARNING, "giving up on record p1")
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    async def test_an_error_counts_as_a_failed_attempt(self) -> None:
        """Otherwise a record the sweep cannot read is retried every tick."""
        graph = FakeGraph()
        _pending(graph)
        reconciler, _ = _reconciler(graph)
        real_get = graph.get_document

        async def _broken(key: str, collection: str) -> dict | None:
            if key == "p1":
                raise RuntimeError("unreadable")
            return await real_get(key, collection)

        graph.get_document = _broken
        await _sweep(graph, reconciler)
        assert graph.docs["p1"][RECONCILE_ATTEMPTS_FIELD] == 1
        assert graph.docs["p1"][DUE_AT] > NOW

    async def test_one_failing_record_does_not_stop_the_page(self) -> None:
        graph = FakeGraph()
        _pending(graph)
        graph.docs["p2"] = {"_key": "p2", "orgId": "org-1", "virtualRecordId": "vr2",
                            "indexingStatus": "COMPLETED",
                            DUPLICATE_RECONCILE_PENDING_FIELD: True, DUE_AT: NOW - 1}
        graph.siblings["vr2"] = ["p2"]
        reconciler, _ = _reconciler(graph)
        real_get = graph.get_document

        async def _flaky(key: str, collection: str) -> dict | None:
            if key == "p1":
                raise RuntimeError("graph hiccup")
            return await real_get(key, collection)

        graph.get_document = _flaky
        assert await _sweep(graph, reconciler) == 1
        assert graph.docs["p2"][DUPLICATE_RECONCILE_PENDING_FIELD] is False

    async def test_query_failure_raises(self) -> None:
        graph = FakeGraph()
        graph.get_records_pending_duplicate_reconcile = AsyncMock(side_effect=RuntimeError("down"))
        reconciler, _ = _reconciler(graph)
        with pytest.raises(RuntimeError):
            await _sweep(graph, reconciler)


class TestOwedCopiesKeepTheirOutcomeForTheFollower:
    async def test_a_copy_that_owes_classification_is_not_given_the_twins_outcome(self) -> None:
        graph = FakeGraph()
        _group(graph, siblings=("owing", "plain"), extractionStatus="COMPLETED")
        for key, owed in (("owing", True), ("plain", None)):
            graph.docs[key].update(indexingStatus="COMPLETED", extractionStatus="NOT_STARTED", contentRev="r",
                                   **({"classifyOwed": True} if owed else {}))
        reconciler, _ = _reconciler(graph)
        assert await reconciler.reconcile("p1", "vr1") is True
        assert graph.docs["owing"]["extractionStatus"] == "NOT_STARTED", "its follower writes the outcome with the taxonomy"
        assert graph.docs["plain"]["extractionStatus"] == "COMPLETED"


class TestTokenFencedFlag:
    """The flag is cleared only on the arm token it read: two arms are told apart even in one millisecond."""

    async def test_two_arms_in_the_same_millisecond_get_two_tokens(self) -> None:
        graph = FakeGraph()
        _group(graph, indexingStatus="COMPLETED")
        await arm_pending_reconcile(graph, "p1", now_ms=lambda: NOW)
        first = graph.docs["p1"][TOKEN]
        await arm_pending_reconcile(graph, "p1", now_ms=lambda: NOW)
        assert (first, graph.docs["p1"][TOKEN]) == (1, 2)
        assert graph.docs["p1"][DUE_AT] == NOW + 600_000

    async def test_a_clear_with_the_older_token_leaves_the_flag(self) -> None:
        graph = FakeGraph()
        _group(graph, indexingStatus="COMPLETED")
        await arm_pending_reconcile(graph, "p1", now_ms=lambda: NOW)
        older = await read_reconcile_token(graph, "p1")
        await arm_pending_reconcile(graph, "p1", now_ms=lambda: NOW)  # a later promotion, same millisecond
        assert await clear_pending_reconcile(graph, "p1", older) is False
        assert graph.docs["p1"][DUPLICATE_RECONCILE_PENDING_FIELD] is True
        assert await clear_pending_reconcile(graph, "p1", 2) is True
        assert graph.docs["p1"][DUPLICATE_RECONCILE_PENDING_FIELD] is False

    async def test_the_sweep_reconciles_a_due_flag_whose_twin_is_still_classifying(self) -> None:
        graph = FakeGraph()
        _pending(graph, extractionStatus="QUEUED", **{TOKEN: 3})
        reconciler, _ = _reconciler(graph)
        assert await _sweep(graph, reconciler) == 1
        assert graph.docs["p1"][DUPLICATE_RECONCILE_PENDING_FIELD] is False

    async def test_a_promotion_arming_during_the_sweeps_reconcile_keeps_its_flag(self) -> None:
        graph = FakeGraph()
        _pending(graph, **{TOKEN: 3})
        reconciler, _ = _reconciler(graph)
        real = reconciler.reconcile

        async def reconcile_while_promoted(record_id: str, vrid: str | None, **kwargs: object) -> bool | None:
            done = await real(record_id, vrid, **kwargs)
            # Armed so that its due time equals the one the sweep read: only the token tells the arms apart.
            await arm_pending_reconcile(graph, record_id, now_ms=lambda: NOW - 600_001)
            return done

        reconciler.reconcile = reconcile_while_promoted  # type: ignore[method-assign]
        assert await _sweep(graph, reconciler) == 0
        doc = graph.docs["p1"]
        assert doc[DUPLICATE_RECONCILE_PENDING_FIELD] is True and doc[TOKEN] == 4


def test_stale_recovery_runs_the_retry() -> None:
    import inspect

    from app import indexing_main

    source = inspect.getsource(indexing_main.recover_in_progress_records)
    assert "retry_pending_duplicate_reconciles(" in source
