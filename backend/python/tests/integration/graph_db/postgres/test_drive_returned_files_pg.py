"""Files that return to the Drive sync, on PostgreSQL. The cases and the simulated Drive are those of
``tests/integration/graph_permissions/connectors/test_drive_returned_files.py`` (Neo4j and ArangoDB).

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# The simulated Google Workspace the unit behaviour tests run on, as in graph_permissions/connectors/conftest.py.
sys.path.insert(0, str(Path(__file__).parents[3] / "unit" / "connectors" / "sources" / "google" / "behaviour"))

from tests.integration.graph_permissions.connectors.test_drive_returned_files import (  # noqa: F401
    graph,
    my_drive,
    sim,
    test_a_file_a_person_deleted_here_stays_away,
    test_a_file_an_earlier_version_left_away_is_back_after_a_full_sync,
    test_a_file_at_the_root_of_a_selected_drive_stays,
    test_a_file_filed_nowhere_stays_while_nobody_is_shown_its_folder,
    test_a_file_filed_nowhere_that_is_back_in_the_selection_stays,
    test_a_file_filed_nowhere_waits_while_its_new_folder_cannot_be_read,
    test_a_file_removed_here_after_refusals_is_back_once_drive_answers,
    test_a_file_returns_with_its_folder_when_drive_reports_it_else_with_the_next_full_sync,
    test_a_file_somebody_outside_its_drive_brings_back_is_open_to_them_alone_at_first,
    test_a_file_that_leaves_a_shared_drive_for_a_personal_one_leaves_the_access_of_its_old_folder,
    test_a_file_that_leaves_the_selection_goes_whichever_feed_is_read_first,
    test_a_file_that_returns_below_a_folder_that_cannot_be_read_yet_opens_to_nobody_more,
    test_a_file_that_returns_below_a_limited_folder_is_open_to_no_plain_member,
    test_a_file_that_returns_elsewhere_leaves_the_access_of_its_old_folder,
    test_a_file_that_returns_in_another_drive_is_open_to_the_people_of_that_one,
    test_a_file_that_returns_is_open_to_whom_drive_opens_it,
    test_a_file_that_waits_and_is_still_to_be_filed_comes_back,
    test_a_folder_filed_nowhere_stays_for_the_selected_one_below_it,
    test_a_folder_filed_nowhere_that_leaves_the_selection_goes_with_its_file,
    test_a_folder_of_files_that_wait_holds_nothing_else_up,
    test_a_listing_that_is_behind_drive_opens_nothing_again,
    test_a_my_drive_file_a_person_deleted_here_stays_away,
    test_a_my_drive_file_an_earlier_version_left_away_is_back_after_a_full_sync,
    test_a_my_drive_file_returns_with_its_folder_when_drive_reports_it,
    test_a_my_drive_file_that_returns_is_open_to_whom_its_owner_shares_it_with,
    test_a_new_process_brings_nothing_back_before_it_has_read_the_groups,
    test_a_removed_file_stays_away_when_the_last_listing_of_the_run_is_behind,
    test_a_removed_file_waits_while_a_group_that_opens_it_cannot_be_read,
    test_a_removed_file_waits_while_the_members_of_its_drive_are_not_known,
    test_a_return_that_stops_halfway_opens_the_file_to_nobody_more,
    test_a_row_from_before_brings_a_file_back_only_when_drive_has_it,
    test_a_row_from_before_brings_a_my_drive_file_back_only_when_drive_has_it,
    test_a_share_that_stayed_returns_with_the_file_when_nobody_manages_its_drive,
    test_a_shortcut_brings_no_file_back_that_is_in_drives_trash,
    test_a_shortcut_brings_no_my_drive_file_back_that_is_in_drives_trash,
    test_an_older_entry_of_a_change_feed_brings_no_removed_file_back,
    test_files_that_wait_hold_nothing_else_up,
    test_what_happens_to_a_file_while_it_waits_is_what_counts,
    test_what_my_drive_takes_out_of_googles_trash_is_back,
    test_what_returns_to_the_selected_folder_is_back_with_the_next_sync,
    test_what_returns_to_the_selected_folder_of_my_drive_is_back_with_the_next_sync,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture
def store() -> None:
    """PostgreSQL alone: ``graph`` opens it when there is no other provider."""
