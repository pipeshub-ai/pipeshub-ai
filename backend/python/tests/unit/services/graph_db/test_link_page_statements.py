"""The backfill page and the catch-up pages of a store read the same row.

Statements are literal text, so each page repeats the row (and, on PostgreSQL, the holder join) instead of formatting
a shared fragment in. A change to one page's row that misses the other would key records differently depending on
which walk reached them.
"""

from __future__ import annotations

import re

from app.services.graph_db.neo4j import link_keys as neo4j_link_keys
from app.services.graph_db.postgres import link_keys as pg_link_keys


def _between(text: str, start: str, end: str) -> str:
    match = re.search(re.escape(start) + r".*?" + re.escape(end), text, re.S)
    assert match, (start, end)
    return match.group(0)


def test_neo4j_pages_read_the_same_row() -> None:
    row = ("OPTIONAL CALL (r) {", "holderId, holderRefsDigest, holderUrls")
    assert _between(neo4j_link_keys._BACKFILL_PAGE, *row) == _between(neo4j_link_keys._CATCH_UP_PAGE, *row)
    assert "r.updatedAtTimestamp AS updatedAtTimestamp" in neo4j_link_keys._CATCH_UP_PAGE


def test_postgres_pages_read_the_same_row_and_holder() -> None:
    for page in (pg_link_keys._CATCH_UP_PAGE, pg_link_keys._CATCH_UP_PAGE_LONG):
        for part in (("SELECT r.id,", 'END AS "holderUrls"'), ("LEFT JOIN LATERAL", ") h ON true")):
            assert _between(pg_link_keys._BACKFILL_PAGE, *part) == _between(page, *part), part
        assert '"updatedAtTimestamp"' in page
