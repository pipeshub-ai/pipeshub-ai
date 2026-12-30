from collections.abc import Iterator

import pytest

from tests.support.bound_org import bind_test_org
from tests.support.config_services import nothing_of_the_test_keeps_running  # noqa: F401  (autouse)


@pytest.fixture
def bound_org() -> Iterator[str]:
    yield from bind_test_org()
