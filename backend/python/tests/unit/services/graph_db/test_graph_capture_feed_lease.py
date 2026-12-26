"""The feed refuses a lease that would count no heartbeat: with none counted the floor is empty, and the feed would hand out a key
whose write at the source may still be running. It also refuses an infinite lease, which PostgreSQL's make_interval rejects on every
read."""
import math

import pytest

from app.services.graph_db.capture.feed import PostgresChangeFeed


@pytest.mark.parametrize("lease_s", [0, 0.0, -5, math.nan, "0", math.inf, -math.inf, "inf", "Infinity"])
def test_a_lease_that_counts_no_heartbeat_or_that_postgresql_cannot_take_is_refused(lease_s) -> None:
    with pytest.raises(ValueError, match="lease_s must be a positive"):
        PostgresChangeFeed(None, None, 1, lease_s)


def test_a_positive_lease_is_kept_as_seconds() -> None:
    assert PostgresChangeFeed(None, None, 1, 30).lease_s == 30.0
