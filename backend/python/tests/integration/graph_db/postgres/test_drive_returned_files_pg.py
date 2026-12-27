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
    test_a_file_returns_with_its_folder_when_drive_reports_it_else_with_the_next_full_sync,
    test_a_file_that_leaves_a_shared_drive_for_a_personal_one_leaves_the_access_of_its_old_folder,
    test_a_file_that_returns_below_a_folder_that_cannot_be_read_yet_opens_to_nobody_more,
    test_a_file_that_returns_below_a_limited_folder_is_open_to_no_plain_member,
    test_a_file_that_returns_elsewhere_leaves_the_access_of_its_old_folder,
    test_a_file_that_returns_in_another_drive_is_open_to_the_people_of_that_one,
    test_a_file_that_returns_is_open_to_whom_drive_opens_it,
    test_a_my_drive_file_a_person_deleted_here_stays_away,
    test_a_my_drive_file_an_earlier_version_left_away_is_back_after_a_full_sync,
    test_a_my_drive_file_returns_with_its_folder_when_drive_reports_it,
    test_a_my_drive_file_that_returns_is_open_to_whom_its_owner_shares_it_with,
    test_a_return_that_stops_halfway_opens_the_file_to_nobody_more,
    test_a_share_that_stayed_returns_with_the_file_when_nobody_manages_its_drive,
    test_what_my_drive_takes_out_of_googles_trash_is_back,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture
def store() -> None:
    """PostgreSQL alone: ``graph`` opens it when there is no other provider."""
