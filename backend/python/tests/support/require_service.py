"""Missing-service handling for integration tests: skip on a laptop, fail in CI.

A suite that "passed" with its store down had skipped every store-backed test. When ``CI`` or ``REQUIRE_SERVICES`` is set
(a workflow sets it), a missing service is a failure.
"""

import os

import pytest


def missing(reason: str) -> None:
    if os.environ.get("CI") == "true" or os.environ.get("REQUIRE_SERVICES") == "1":
        pytest.fail(f"required service is missing in CI: {reason}", pytrace=False)
    pytest.skip(reason)


def missing_when_required(reason: str) -> None:
    """A service this job is meant to run against, asked for explicitly: fail when ``REQUIRE_SERVICES=1`` is set (the job's own opt-in), skip
    otherwise, ``CI=true`` alone included (a job with no stores, such as the offline integration run, relies on the skips)."""
    if os.environ.get("REQUIRE_SERVICES") == "1":
        pytest.fail(f"required service is missing: {reason}", pytrace=False)
    pytest.skip(reason)
