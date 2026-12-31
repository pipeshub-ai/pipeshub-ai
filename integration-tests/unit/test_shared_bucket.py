"""Unit tests for comparing records with a bucket other suites write to (no live services).

The nightly S3 tests compared a whole shared bucket and failed on the files another suite uploaded or deleted meanwhile.
These pin both sides: another suite's changes are not reported, and a record the sync lost, added or duplicated is.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from helper.run_folder import new_run_folder
from helper.shared_bucket import files_to_count, in_run_folder, not_one_record, record_changes, steady_files

pytestmark = pytest.mark.unit

FIXTURES = ["b/docs", "b/docs/a.txt", "b/top.txt"]
# A folder an earlier run left behind: nobody writes to it any more.
LEFTOVER = ["b/it-7-1-aaaaaaaa", "b/it-7-1-aaaaaaaa/sets", "b/it-7-1-aaaaaaaa/sets/old.csv"]
RECORDS = [*FIXTURES, *LEFTOVER, "b/it-9-1-bbbbbbbb", "b/it-9-1-bbbbbbbb/gone.csv"]
STEADY = {"b/docs/a.txt", "b/top.txt", "b/it-7-1-aaaaaaaa/sets/old.csv"}


class TestSteadyFiles:
    def test_a_file_every_listing_holds_in_the_same_state_is_steady_whoever_wrote_it(self):
        listing = {"docs/a.txt": ("e1", 1), "it-7-1-aaaaaaaa/old.csv": ("e2", 1)}
        assert steady_files("b", listing, dict(listing), dict(listing)) == {"b/docs/a.txt", "b/it-7-1-aaaaaaaa/old.csv"}

    @pytest.mark.parametrize("later", [
        {}, {"a": ("e2", 1)}, {"a": ("e1", 2)},
    ], ids=["deleted", "other-content", "written-again-with-the-same-content"])
    def test_a_file_that_changed_between_two_listings_is_not(self, later):
        first = {"a": ("e1", 1)}
        assert steady_files("b", first, later) == set()
        assert steady_files("b", first, later, first) == set(), "nor when it is back later"

    def test_a_file_that_came_later_and_a_folder_placeholder_are_not(self):
        assert steady_files("b", {"docs/": ("e", 1)}, {"docs/": ("e", 1), "new.txt": ("e", 1)}) == set()


class TestInRunFolder:
    def test_a_run_folder_and_what_is_in_it(self):
        folder = new_run_folder()
        assert in_run_folder(f"b/{folder}sets/1/data.xlsx")
        assert in_run_folder(f"b/{folder.rstrip('/')}"), "the folder's own record"

    @pytest.mark.parametrize("external_id", ["b/docs/a.txt", "b/docs/it-1-1-aaaaaaaa/a.txt", "it-bucket/docs/a.txt", "b"])
    def test_anything_else_is_not(self, external_id):
        assert not in_run_folder(external_id)


class TestRecordChanges:
    def test_what_another_suite_added_changed_or_deleted_is_not_reported(self):
        after = [r for r in RECORDS if r != "b/it-9-1-bbbbbbbb/gone.csv"]
        after += ["b/it-9-1-bbbbbbbb/sets", "b/it-9-1-bbbbbbbb/sets/new.csv", "b/it-9-2-cccccccc", "b/it-9-2-cccccccc/x"]
        assert record_changes(RECORDS, after, STEADY) == {}

    @pytest.mark.parametrize("lost", [*FIXTURES, *LEFTOVER])
    def test_a_lost_record_is_reported_for_every_file_that_did_not_change_and_the_folders_above_it(self, lost):
        assert record_changes(RECORDS, [r for r in RECORDS if r != lost], STEADY) == {lost: (1, 0)}

    @pytest.mark.parametrize("doubled", [*FIXTURES, *LEFTOVER])
    def test_a_duplicate_is_reported_even_when_the_total_stays_the_same(self, doubled):
        after = [*(r for r in RECORDS if r != "b/it-9-1-bbbbbbbb/gone.csv"), doubled]
        assert len(after) == len(RECORDS)
        assert record_changes(RECORDS, after, STEADY) == {doubled: (1, 2)}

    def test_a_record_that_appears_outside_the_run_folders_is_reported(self):
        assert record_changes(RECORDS, [*RECORDS, "b/ghost.txt"], STEADY) == {"b/ghost.txt": (0, 1)}


class TestFilesToCount:
    NEW = "b/it-9-1-bbbbbbbb/new.csv"      # uploaded by another suite after the first listing

    def _changes(self, before: list[str], after: list[str]) -> dict[str, tuple[int, int]]:
        return record_changes(before, after, files_to_count(before, STEADY, {*STEADY, self.NEW}))

    @pytest.mark.parametrize("copies", [0, 2], ids=["lost", "duplicated"])
    def test_a_file_the_first_sync_met_after_its_listing_is_counted(self, copies):
        before = [*RECORDS, self.NEW]
        assert self._changes(before, [*RECORDS, *[self.NEW] * copies]) == {self.NEW: (1, copies)}
        assert self._changes(before, before) == {}

    def test_a_file_uploaded_after_the_first_sync_may_get_its_record(self):
        assert self._changes(RECORDS, [*RECORDS, self.NEW]) == {}

    @pytest.mark.parametrize("copies", [0, 1, 2], ids=["lost", "stored", "duplicated"])
    def test_that_file_must_have_one_record_after_the_sync_it_was_there_for(self, copies):
        assert not_one_record({*STEADY, self.NEW}, [*RECORDS, *[self.NEW] * copies]) == ({} if copies == 1 else {self.NEW: copies})


def test_the_s3_listing_gives_each_objects_etag_and_time_across_pages():
    from connectors.s3.s3_storage_helper import S3StorageHelper

    storage = S3StorageHelper.__new__(S3StorageHelper)
    storage._client = MagicMock()
    storage._client.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": "a", "ETag": '"1"', "LastModified": 1}]}, {}, {"Contents": [{"Key": "b", "ETag": '"2"', "LastModified": 2}]},
    ]
    assert storage.object_states("bucket") == {"a": ('"1"', 1), "b": ('"2"', 2)}
    storage._client.get_paginator.return_value.paginate.assert_called_once_with(Bucket="bucket")
