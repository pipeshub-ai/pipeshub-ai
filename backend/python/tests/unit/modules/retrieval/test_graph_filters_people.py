"""``filters.people`` never reaches the graph as a metadata term.

It is validated and kept on the request for the steps that apply them. Turned into metadata terms, a person's
email would be logged with the filters and the accessible-records cache would be skipped.
"""

from __future__ import annotations

from app.core import org_context
from app.modules.retrieval.filter_schema import validate_request_filters
from app.modules.retrieval.retrieval_service import _graph_filters
from tests.unit.services.graph_db.test_accessible_records_provider_routing import (
    KB_APP,
    ORG,
    RECORD_LEVEL_CONNECTOR,
    USER,
    RecordingCache,
    _provider,
)

EMAIL = "priya@example.com"


def _people_and_types() -> dict:
    return validate_request_filters({
        "people": [{"roles": ["author"], "emails": ["Priya@Example.com"], "self": True}],
    })


def test_people_and_types_never_become_metadata_terms() -> None:
    graph = _graph_filters(_people_and_types())
    assert "people" not in graph
    assert EMAIL not in repr(graph).lower()


def test_other_keys_are_kept_beside_them() -> None:
    graph = _graph_filters({**_people_and_types(), "apps": ["a1"], "departments": ["Eng"], "strictScope": True})
    assert graph == {"apps": ["a1"], "departments": ["Eng"], "strictScope": True}


async def test_a_people_and_types_request_still_reads_the_cache() -> None:
    cache = RecordingCache()
    # App-level connectors are always read live, so only a connector that uses the cache can show it was not skipped.
    provider = _provider(cache, apps=[RECORD_LEVEL_CONNECTOR, KB_APP])

    with org_context.for_org(ORG, job="test"):
        await provider.get_accessible_virtual_record_ids(USER, ORG, filters=_graph_filters(_people_and_types()))

    assert ("cusr", "conn-rec") in cache.routes, "a request with only people skipped the accessible-records cache"
    assert EMAIL not in repr(provider.logger.mock_calls).lower()
