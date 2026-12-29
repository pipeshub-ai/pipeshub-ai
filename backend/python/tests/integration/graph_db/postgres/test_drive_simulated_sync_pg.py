"""Google Drive syncs that take access away, on PostgreSQL: a member leaves a shared drive, a folder turns limited, a share is
taken back, someone leaves the directory and returns, a group changes on a drive whose sharing nobody reads.

The cases, the simulated Drive and their check are those of
``tests/integration/graph_permissions/connectors/test_foreign_drive_simulated_sync.py`` and
``test_drive_reindex_beside_sync.py`` beside it (Neo4j and ArangoDB).
Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# The simulated Google Workspace the unit behaviour tests run on, as in graph_permissions/connectors/conftest.py.
sys.path.insert(0, str(Path(__file__).parents[3] / "unit" / "connectors" / "sources" / "google" / "behaviour"))

from tests.integration.graph_permissions.connectors.test_drive_reindex_beside_sync import (  # noqa: F401
    test_a_full_sync_asks_who_still_opens_a_file_of_a_drive_whose_sharing_nobody_reads,
    test_a_group_that_changed_is_followed_on_a_restricted_drive_nobody_lists,
)
from tests.integration.graph_permissions.connectors.test_foreign_drive_simulated_sync import (  # noqa: F401
    graph,
    partnership,
    sim,
    test_a_file_shared_with_a_person_who_is_no_member_follows_its_folder,
    test_a_file_that_moves_below_a_limited_folder_during_a_sync_stays_there_for_later_readers,
    test_a_folder_limited_in_the_orgs_own_drive,
    test_a_leaver_who_was_gone_from_the_directory_comes_back,
    test_a_member_who_leaves_the_orgs_own_drive,
    test_a_share_taken_back_in_the_orgs_own_drive,
    test_what_one_orgs_sync_moves_asks_about_or_waits_for_changes_nothing_in_the_other,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture
def store() -> None:
    """PostgreSQL alone: ``graph`` opens it when there is no other provider."""
