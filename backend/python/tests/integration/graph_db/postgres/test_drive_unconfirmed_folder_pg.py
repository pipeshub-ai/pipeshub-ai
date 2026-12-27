"""Files whose folder no Manager can be asked for, on PostgreSQL. The cases and the simulated Drive are those of
``tests/integration/graph_permissions/connectors/test_drive_unconfirmed_folder.py`` (Neo4j and ArangoDB).

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# The simulated Google Workspace the unit behaviour tests run on, as in graph_permissions/connectors/conftest.py.
sys.path.insert(0, str(Path(__file__).parents[3] / "unit" / "connectors" / "sources" / "google" / "behaviour"))


from tests.integration.graph_permissions.connectors.test_drive_unconfirmed_folder import (  # noqa: F401
    graph,
    sim,
    test_a_file_moved_below_a_limited_folder_is_open_to_no_plain_member,
    test_a_file_moved_between_limited_folders_leaves_the_people_of_the_first,
    test_a_file_moved_out_of_a_folder_leaves_its_group_though_the_directory_does_not_list_it,
    test_a_file_moved_to_another_folder_leaves_the_people_of_the_old_one,
    test_a_file_only_an_outsider_reads_stays_unless_a_member_answers_that_it_moved,
    test_a_file_taken_out_of_its_folder_is_filed_again_though_the_run_stopped,
    test_a_file_that_moves_below_a_limited_folder_during_a_sync_stays_there_for_later_readers,
    test_a_file_that_moves_to_another_drive_during_a_sync_does_not_take_its_folder_along,
    test_a_file_that_returns_below_a_limited_folder_is_open_to_no_plain_member,
    test_a_file_that_stays_keeps_its_readers,
    test_a_file_whose_folder_was_limited_is_closed_before_the_folder_is_read_and_filed_again_after_it,
    test_a_folder_a_reader_was_shown_counts_only_while_they_are_shown_it,
    test_a_folder_shown_before_a_file_moved_does_not_stand_against_the_manager,
    test_a_member_a_limited_folder_leaves_out_opens_what_is_shared_with_them,
    test_a_member_group_the_directory_does_not_list_keeps_its_file_until_it_is_listed,
    test_a_member_told_no_folder_takes_a_file_out_of_an_open_one_until_somebody_answers,
    test_a_member_who_answers_settles_an_open_place_though_a_member_group_is_not_listed,
    test_a_new_file_is_open_to_whom_it_is_shared_with_while_a_member_group_is_not_listed,
    test_a_reindex_asks_again_where_a_file_is,
    test_more_files_than_are_kept_by_id_are_filed_again_by_a_full_listing_of_their_drive,
    test_nothing_is_decided_while_the_members_cannot_be_asked,
    test_one_member_who_cannot_be_asked_does_not_hold_the_file,
    test_the_group_of_a_limited_folder_has_its_file_again_once_one_of_them_reads_it,
    test_the_group_of_a_limited_folder_keeps_its_file,
    test_the_people_of_a_folder_keep_its_file_in_a_drive_without_a_member_to_ask,
    test_what_an_earlier_version_left_filed_is_put_right_by_the_first_sync,
    test_what_was_removed_before_the_first_sync_goes_though_a_drive_is_unread,
    test_where_the_members_are_refused_for_good_the_people_of_the_folder_tell_whether_a_file_moved,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture
def store() -> None:
    """PostgreSQL alone: ``graph`` opens it when there is no other provider."""
