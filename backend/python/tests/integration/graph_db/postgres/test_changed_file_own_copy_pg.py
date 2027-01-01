"""``tests/integration/graph_db/test_changed_file_own_copy_real_backends.py`` on PostgreSQL: the same world and cases.

The case with a holder outside the run's own rows is left out: this store returns only those rows.

Needs a migrated database (PG_CORE_URL, PG_POOLER=none); it fails or skips loudly without one (``pg_required``).
"""
import pytest

from tests.integration.graph_db.test_changed_file_own_copy_real_backends import (  # noqa: F401
    make_world,
    swap,
    test_a_copy_released_to_waiting_files_is_read_again_under_its_guard,
    test_a_duplicate_for_another_collection,
    test_a_failed_holder_read_fails_the_event,
    test_a_file_changed_while_in_the_trash,
    test_a_file_restored_after_the_other_moved_off_the_copy_serves_its_own_text,
    test_a_file_that_joins_after_the_holders_were_counted,
    test_a_forced_run_over_a_clean_copy_rebuilds_it_in_place,
    test_a_forced_run_sent_as_a_new_record,
    test_a_holder_read_that_keeps_timing_out_ends_the_file_failed_on_its_old_text,
    test_a_holder_without_a_checksum_keeps_the_copy_from_being_rebuilt,
    test_a_new_record_run_asks_for_the_holders_itself,
    test_a_release_holds_the_copy_until_the_waiting_files_have_it,
    test_a_resumed_run_whose_marker_names_the_shared_copy,
    test_a_saved_change_leaves_the_other_files_copy,
    test_a_stranded_record_is_sent_again,
    test_an_attach_that_read_its_twin_first_is_counted,
    test_an_edit_saved_while_the_file_is_being_indexed_is_indexed_after_it,
    test_an_edit_that_makes_the_file_equal_to_another_names_its_revision,
    test_both_files_change_at_once,
    test_forced_runs_over_a_mixed_copy_give_each_file_its_own_text,
    test_forced_runs_over_a_mixed_copy_with_no_indexed_copy_mark,
    test_holder_reads_per_run,
    test_runs_after_stored_content_is_lost_give_each_file_its_own_text,
    test_the_other_file_is_in_the_trash,
    test_three_files_on_one_copy,
)
from tests.integration.test_duplicate_copies_found_by_real_search_e2e import (
    _connect_postgres,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]


@pytest.fixture
async def graph(pg_required: None, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    provider = await _connect_postgres(monkeypatch)
    yield provider
    await provider.disconnect()
