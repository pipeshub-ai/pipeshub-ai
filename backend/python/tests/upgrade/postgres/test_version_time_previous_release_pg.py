"""Version times across the previous release, on PostgreSQL: one phase a run (tests/support/version_time_upgrade.py).

Run only by .github/workflows/version-time-upgrade.yml (phase A and C on this build, B on the previous release).
"""

from __future__ import annotations

import pytest

from app.core.org_context import OrgContext, bind
from tests.support import version_time_upgrade as up

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
TAG = "postgres"


async def test_version_times_across_the_previous_release(pg_provider: object) -> None:
    import uuid

    step = up.phase()
    org = uuid.uuid4().hex[:24] if step == "A" else up.load(TAG)["org"]
    with bind(OrgContext(org, None, "job", "job:test", "t")):
        if step == "A":
            await up.phase_a(pg_provider, TAG, org)
        elif step == "B":
            await up.phase_b(pg_provider, TAG)
        else:
            await up.phase_c(pg_provider, TAG)
