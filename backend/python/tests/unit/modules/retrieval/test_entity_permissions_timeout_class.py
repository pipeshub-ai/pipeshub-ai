"""An entity search that ran out of time is a slow graph, not our bug: its failure line is a WARNING."""

import logging

from app.modules.retrieval.entity_permissions import EntitySearchTimedOut
from app.utils.error_class import classify_error, level_for


def test_an_entity_search_timeout_is_a_timeout() -> None:
    error_class = classify_error(EntitySearchTimedOut("Entity search timed out"))

    assert error_class == "timeout"
    assert level_for(error_class) == logging.WARNING
