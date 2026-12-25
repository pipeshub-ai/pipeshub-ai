"""Process_monitor.sh starts the paid-call endpoint only when PAID_CALLS_ENABLED says so, waits for
its health once at start, and stops the container on a malformed flag."""

import pathlib

import pytest

from tests.unit.deployment.test_process_monitor_kh_read import _run as _run_monitor

#: The bound on one run, under the test's own 30 s timeout; a run normally ends at startup in about a second.
BOUND_S = 20


def _started(_lines: list[str], out: str) -> bool:
    return "All services started" in out


def _run(tmp_path: pathlib.Path, count: str, env: dict[str, str] | None = None) -> tuple[int, list[str], str]:
    """Runs the monitor until it has started every service (or exited), never for a fixed time."""
    return _run_monitor(tmp_path, count, env, seconds=BOUND_S, until=_started)


def _paid_calls_starts(lines: list[str]) -> list[str]:
    return [ln for ln in lines if ln == "start app.paid_calls_main"]


def test_off_by_default_starts_nothing(tmp_path: pathlib.Path) -> None:
    code, lines, out = _run(tmp_path, "0")
    assert code == -1, out
    assert _started(lines, out), "startup finished before the check, so an absent start is not just a late one"
    assert not _paid_calls_starts(lines), out
    assert not any(":8094/health" in ln for ln in lines)


@pytest.mark.parametrize("value", ["true", "1", "yes"])
def test_enabled_starts_it_once_and_waits_for_its_health(tmp_path: pathlib.Path, value: str) -> None:
    code, lines, out = _run(tmp_path, "0", {"PAID_CALLS_ENABLED": value})
    assert code == -1, out
    assert len(_paid_calls_starts(lines)) == 1, out
    assert any("localhost:8094/health" in ln for ln in lines), out
    assert "start app.indexing_main" in lines, "the rest of the application still starts"


def test_a_malformed_flag_stops_the_container_before_anything_is_waited_for(tmp_path: pathlib.Path) -> None:
    code, lines, out = _run(tmp_path, "0", {"PAID_CALLS_ENABLED": "maybe"})
    assert code == 1, out
    assert "PAID_CALLS_ENABLED='maybe' is not a boolean" in out
    assert not _paid_calls_starts(lines)


def test_the_port_follows_paid_calls_port(tmp_path: pathlib.Path) -> None:
    _, lines, out = _run(tmp_path, "0", {"PAID_CALLS_ENABLED": "true", "PAID_CALLS_PORT": "9094"})
    assert any("localhost:9094/health" in ln for ln in lines), out


def test_a_mounted_certificate_makes_the_health_wait_use_https(tmp_path: pathlib.Path) -> None:
    _, lines, out = _run(tmp_path, "0", {"PAID_CALLS_ENABLED": "true", "PAID_CALLS_TLS_CERT_FILE": "/etc/paid-calls-tls/tls.crt"})
    assert any("https://localhost:8094/health" in ln for ln in lines), out
