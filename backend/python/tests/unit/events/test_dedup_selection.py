"""Which duplicate decides a record's fate.

Under ``single`` every record resolves to one collection, so any duplicate is
*the* duplicate and the ordering below cannot be observed. Under
``per_connector_type`` it is the whole game: a Slack copy of a file has left
nothing behind in the Drive collection, so it can neither stand in for the
missing vectors nor be worth waiting on.

The failure this guards is order dependence. Picking the first duplicate of any
status and only then asking which collection it belongs to makes the answer
depend on the order the graph happened to return rows in — a different
collection's copy arriving first would send a record off to re-index content
its own collection already holds, and would let two records index the same
content into one collection at once.
"""

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.events.dedup import (
    DedupDecision,
    DuplicateMatch,
    select_duplicate,
    will_promote_queued_copies,
)

DRIVE = "drive_records"
SLACK = "slack_records"


def _rec(key: str, status: str, collection: str, vrid: str | None = "vr-1") -> dict:
    return {
        "_key": key,
        "indexingStatus": status,
        "virtualRecordId": vrid,
        "_collection": collection,
    }


def _resolver(record) -> str | None:
    return record.get("_collection")


def _select(duplicates, current=DRIVE):
    return select_duplicate(duplicates, current, _resolver)


COMPLETED = ProgressStatus.COMPLETED.value
IN_PROGRESS = ProgressStatus.IN_PROGRESS.value
EMPTY = ProgressStatus.EMPTY.value
FAILED = ProgressStatus.FAILED.value


class TestPriorityOrder:
    def test_same_collection_finished_wins_over_everything(self):
        match = _select(
            [
                _rec("other-done", COMPLETED, SLACK),
                _rec("same-inflight", IN_PROGRESS, DRIVE),
                _rec("same-done", COMPLETED, DRIVE),
            ]
        )
        assert match.record["_key"] == "same-done"
        assert match.same_collection and match.is_processed

    def test_same_collection_finished_wins_even_when_listed_last(self):
        """The order-dependence bug: a different collection's copy arriving
        first must not decide the outcome."""
        match = _select(
            [_rec("other-done", COMPLETED, SLACK), _rec("same-done", COMPLETED, DRIVE)]
        )
        assert match.record["_key"] == "same-done"

    def test_same_collection_inflight_beats_other_collection_finished(self):
        """Waiting for the collection's own work beats re-indexing content it
        is already producing."""
        match = _select(
            [
                _rec("other-done", COMPLETED, SLACK),
                _rec("same-inflight", IN_PROGRESS, DRIVE),
            ]
        )
        assert match.record["_key"] == "same-inflight"
        assert match.same_collection and not match.is_processed

    def test_other_collection_finished_used_when_nothing_local(self):
        match = _select([_rec("other-done", COMPLETED, SLACK)])
        assert match.record["_key"] == "other-done"
        assert not match.same_collection and match.is_processed

    def test_other_collection_inflight_is_the_last_resort(self):
        match = _select([_rec("other-inflight", IN_PROGRESS, SLACK)])
        assert match.record["_key"] == "other-inflight"
        assert not match.same_collection and not match.is_processed

    def test_finished_beats_inflight_within_the_same_collection(self):
        match = _select(
            [_rec("same-inflight", IN_PROGRESS, DRIVE), _rec("same-done", COMPLETED, DRIVE)]
        )
        assert match.record["_key"] == "same-done"

    def test_finished_beats_inflight_within_the_other_collection(self):
        match = _select(
            [
                _rec("other-inflight", IN_PROGRESS, SLACK),
                _rec("other-done", COMPLETED, SLACK),
            ]
        )
        assert match.record["_key"] == "other-done"


class TestWhatCountsAsUsable:
    def test_an_empty_duplicate_counts_as_finished(self):
        """EMPTY genuinely produced no vectors — reusing it means this record
        is empty too, not that indexing was skipped by mistake."""
        match = _select([_rec("same-empty", EMPTY, DRIVE, vrid=None)])
        assert match.is_processed

    def test_a_completed_duplicate_without_a_vrid_is_not_reusable(self):
        """Nothing to reuse and nothing to point at."""
        assert _select([_rec("no-vrid", COMPLETED, DRIVE, vrid=None)]) is None

    def test_failed_duplicates_are_ignored(self):
        assert _select([_rec("failed", FAILED, DRIVE)]) is None

    def test_no_duplicates_is_no_match(self):
        assert _select([]) is None

    def test_none_entries_are_skipped(self):
        match = _select([None, _rec("same-done", COMPLETED, DRIVE)])
        assert match.record["_key"] == "same-done"


class TestUnresolvableCollections:
    def test_a_duplicate_whose_collection_is_unknown_counts_as_elsewhere(self):
        """Treating it as local would skip indexing on an unproven match, and
        that is the one outcome with no repair path."""
        match = select_duplicate(
            [_rec("unknown", COMPLETED, SLACK)], DRIVE, lambda r: None
        )
        assert not match.same_collection

    def test_an_unresolvable_current_collection_matches_nothing_locally(self):
        match = select_duplicate([_rec("done", COMPLETED, DRIVE)], None, _resolver)
        assert not match.same_collection


class TestSingleCollectionDegeneratesToTodaysBehaviour:
    """Every record resolves to one collection, so any duplicate is local."""

    def test_any_finished_duplicate_is_a_same_collection_match(self):
        match = select_duplicate(
            [_rec("a", COMPLETED, "records"), _rec("b", COMPLETED, "records")],
            "records",
            _resolver,
        )
        assert match.same_collection and match.is_processed

    def test_inflight_duplicate_is_a_same_collection_match(self):
        match = select_duplicate(
            [_rec("a", IN_PROGRESS, "records")], "records", _resolver
        )
        assert match.same_collection and not match.is_processed


class TestDedupDecisionDefaults:
    def test_defaults_to_index_with_no_reused_identity(self):
        decision = DedupDecision()
        assert decision.virtual_record_id is None
        assert decision.skip_indexing is False

    def test_is_immutable(self):
        """The decision is read after the fact to set the record's VRID;
        a mutable one could be changed between decision and use."""
        import dataclasses

        with pytest.raises(dataclasses.FrozenInstanceError):
            DedupDecision().skip_indexing = True

    def test_match_is_immutable(self):
        import dataclasses

        match = DuplicateMatch(record={}, same_collection=True, is_processed=True)
        with pytest.raises(dataclasses.FrozenInstanceError):
            match.same_collection = False


QUEUED = ProgressStatus.QUEUED.value
PAUSED = ProgressStatus.PAUSED.value
PENDING_EXTRACTION = (QUEUED, IN_PROGRESS, PAUSED)


class TestSearchabilityDoesNotWaitOnEnrichment:
    """A same-collection copy follows its twin's indexing: an indexed twin is finished whatever its enrichment."""

    @staticmethod
    def _twin(extraction: str, collection: str = DRIVE, **extra) -> dict:
        return {**_rec("twin", COMPLETED, collection), "extractionStatus": extraction, **extra}

    @pytest.mark.parametrize("extraction", PENDING_EXTRACTION)
    def test_an_indexed_same_collection_twin_is_finished_whatever_its_enrichment(self, extraction: str) -> None:
        # No enrichment window either: the twin's age and start time do not matter.
        match = select_duplicate(
            [self._twin(extraction, processingStartedAt=1)], DRIVE, _resolver, enrichment_live_after_ms=1_000
        )
        assert match == DuplicateMatch(record=match.record, same_collection=True, is_processed=True)

    def test_a_twin_still_indexing_is_waited_on(self) -> None:
        match = select_duplicate([_rec("twin", IN_PROGRESS, DRIVE)], DRIVE, _resolver)
        assert match == DuplicateMatch(record=match.record, same_collection=True, is_processed=False)

    def test_a_completed_twin_without_a_vrid_is_not_finished(self) -> None:
        assert select_duplicate([_rec("twin", COMPLETED, DRIVE, vrid=None)], DRIVE, _resolver) is None

    def test_only_indexing_ahead_promotes_copies(self) -> None:
        for extraction in PENDING_EXTRACTION:
            assert not will_promote_queued_copies(self._twin(extraction), 1_000)
        assert will_promote_queued_copies(_rec("t", QUEUED, DRIVE), 1_000)
        assert will_promote_queued_copies(_rec("t", IN_PROGRESS, DRIVE), None)
        assert not will_promote_queued_copies(_rec("t", COMPLETED, DRIVE), None)


class TestOtherCollectionPoolUnchanged:
    """Another collection's twin that is still enriching lends no vrid: its copy proceeds with its own."""

    @pytest.mark.parametrize("extraction", (QUEUED, IN_PROGRESS))
    def test_a_classifying_twin_elsewhere_is_in_flight_not_reused(self, extraction: str) -> None:
        twin = {**_rec("twin", COMPLETED, SLACK), "extractionStatus": extraction, "processingStartedAt": 5_000}
        match = select_duplicate([twin], DRIVE, _resolver, enrichment_live_after_ms=1_000)
        assert match == DuplicateMatch(record=twin, same_collection=False, is_processed=False)

    def test_an_abandoned_one_elsewhere_is_ignored(self) -> None:
        twin = {**_rec("twin", COMPLETED, SLACK), "extractionStatus": IN_PROGRESS, "processingStartedAt": 500}
        assert select_duplicate([twin], DRIVE, _resolver, enrichment_live_after_ms=1_000) is None

    def test_a_finished_twin_elsewhere_lends_its_vrid(self) -> None:
        twin = {**_rec("twin", COMPLETED, SLACK), "extractionStatus": FAILED}
        match = select_duplicate([twin], DRIVE, _resolver, enrichment_live_after_ms=1_000)
        assert match == DuplicateMatch(record=twin, same_collection=False, is_processed=True)

    def test_a_finished_twin_is_preferred(self) -> None:
        done = {**_rec("done", COMPLETED, SLACK), "extractionStatus": FAILED}
        enriching = {**_rec("e", COMPLETED, SLACK), "extractionStatus": IN_PROGRESS, "processingStartedAt": 5_000}
        match = select_duplicate([enriching, done], DRIVE, _resolver, enrichment_live_after_ms=1_000)
        assert match.record["_key"] == "done" and match.is_processed
