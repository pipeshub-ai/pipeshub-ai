"""PostgreSQL answers "who may see this" although it does not stamp access fields."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.graph_db.postgres.permission_stamps import PostgresStampGraph
from app.services.graph_db.postgres.provider import PostgresGraphProvider


def test_postgres_serves_explain_and_still_no_stamping() -> None:
    provider = PostgresGraphProvider(logging.getLogger("t"), MagicMock())

    assert isinstance(provider.explain_graph(), PostgresStampGraph)
    assert not provider.serves("permission_stamp_graph")
    with pytest.raises(NotImplementedError):
        provider.permission_stamp_graph()


def test_every_other_store_explains_over_the_graph_it_stamps() -> None:
    class Store:
        def permission_stamp_graph(self) -> str:
            return "stamped"

    assert IGraphDBProvider.explain_graph(Store()) == "stamped"
