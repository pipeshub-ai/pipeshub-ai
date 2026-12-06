"""Fixtures for the push-path tests."""

from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[None]:
    # Overrides the localKB folder's request-style binding: the push sweeps run as jobs that bind each org themselves,
    # and binding one inside another org is refused.
    yield
