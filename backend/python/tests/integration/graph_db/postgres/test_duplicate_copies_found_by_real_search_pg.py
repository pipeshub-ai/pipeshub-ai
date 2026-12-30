"""The real-search proof of the duplicate-copy enrichment on PostgreSQL (the leg of ``tests/integration/test_duplicate_copies_found_by_real_search_e2e.py``).

The same world and tests with the backend fixed to ``postgres``: real attach and promotion, the real vector-membership sync into a real
Qdrant, ``RetrievalService.search_with_filters``, the grep surface and the knowledge-graph entity filter. A user of the copy's connector
finds the copy, a user of the twin's finds the twin, a third user finds neither. It skips loudly (``pg_required``) without
``PG_CORE_URL``, and pg-runtime fails the job on any skip.

Needs a migrated database (PG_CORE_URL, PG_POOLER=none) and Qdrant (QDRANT_IT_HOST, QDRANT_IT_PORT: its REST port).
"""
import pytest

from tests.integration.test_duplicate_copies_found_by_real_search_e2e import (  # noqa: F401
    named_entities_on,
    test_copies_are_found_by_their_reader_in_real_vector_search_and_grep,
    test_copies_are_found_through_the_entity_filter_once_the_twin_has_entities,
    world,
    world_with_twin_entities,
)

# The imported tests mean the container route, as in their own module; its pytestmark does not come with the import.
pytestmark = [pytest.mark.integration, pytest.mark.timeout(600), pytest.mark.usefixtures("container_filter_on")]


@pytest.fixture
def backend(pg_required: None) -> str:
    return "postgres"
