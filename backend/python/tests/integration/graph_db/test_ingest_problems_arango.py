"""The problem listing of the custom source rows on a real ArangoDB."""
from __future__ import annotations

import pytest

from tests.integration.graph_db import ingest_problems_cases as cases
from tests.integration.graph_db.ingest_rows_contract import case_id
from tests.integration.graph_db.test_ingest_rows_arango import (  # noqa: F401 - the fixture
    harness,
)

pytestmark = [pytest.mark.integration, pytest.mark.arango_only, pytest.mark.timeout(300)]


@pytest.mark.parametrize("case", cases.CASES, ids=case_id)
async def test_ingest_problems(harness, case) -> None:  # noqa: F811
    await case(harness)
