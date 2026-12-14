"""Markers for the load-test harness's own tests."""


def pytest_configure(config) -> None:
    config.addinivalue_line("markers", "docker: needs a Docker daemon (cgroup v2); runs only with LT_SOAK_LIVE=1")
