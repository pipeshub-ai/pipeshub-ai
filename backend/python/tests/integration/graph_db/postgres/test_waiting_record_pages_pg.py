"""The keyset page of the waiting records on the PostgreSQL graph store (pg-runtime).

The cases are those of ``tests/integration/graph_db/test_waiting_record_pages_real_backends.py`` (backend-matrix runs them on Neo4j and ArangoDB),
run here on PostgreSQL with the ``world`` fixture limited to that store, so that each CI job runs exactly the stores it starts. Needs PG_CORE_URL (a
migrated database, PG_POOLER=none); without it the case fails under CI and skips locally.
"""
from __future__ import annotations

import pytest

from tests.integration.graph_db import test_waiting_record_pages_real_backends as shared
from tests.integration.graph_db.waiting_pages_support import world_fixture

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

world = world_fixture(("postgres",))

# Every case of the shared file, by name, so that a case added there runs here too.
globals().update({name: case for name, case in vars(shared).items() if name.startswith("test_")})
