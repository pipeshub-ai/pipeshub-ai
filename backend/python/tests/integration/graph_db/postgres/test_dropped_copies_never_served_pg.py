"""The PostgreSQL leg of ``tests/integration/test_dropped_copies_never_served_e2e.py``: the same world and tests with the
backend fixed to ``postgres``. Needs a migrated database (PG_CORE_URL, PG_POOLER=none) and Qdrant (QDRANT_IT_HOST, QDRANT_IT_PORT).
"""
import pytest

from tests.integration.test_dropped_copies_never_served_e2e import (  # noqa: F401
    named_entities_on,
    quick_confirming_reads,
    test_a_dropped_page_is_not_completed_by_its_twin,
    test_a_dropped_page_over_the_page_limit_keeps_no_index,
    test_a_dropped_twin_leaves_the_other_readers_copy_as_it_was,
    test_a_page_is_read_only_while_somebody_holds_it,
    test_a_rebuild_from_stored_content_published_before_the_drop_fails_hidden,
    test_a_refused_read_is_final_and_leaves_the_page_hidden,
    test_a_refused_read_leaves_a_good_copy_served_until_a_reader_is_back,
    test_a_reindex_published_before_the_drop_does_not_touch_the_twins_copy,
    test_a_stored_page_its_first_reader_walks_is_sent_once,
    test_points_no_record_holds_are_never_served,
    test_switching_off_and_on_does_not_bring_the_copy_back,
    test_the_switch_does_not_wait_for_indexing_and_takes_the_page_off_its_copy,
    world,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600), pytest.mark.usefixtures("container_filter_on")]


@pytest.fixture
def backend(pg_required: None) -> str:
    return "postgres"
