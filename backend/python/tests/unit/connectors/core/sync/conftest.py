import pytest

from app.connectors.core.sync import resume_claim as rc


@pytest.fixture(autouse=True)
def _store_clock_state_left_as_found():  # noqa: ANN202
    rc.reset_pod_clock_state()
    yield
    rc.reset_pod_clock_state()
