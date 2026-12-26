"""``missing_when_required``: a job that has no stores (the offline integration run) skips on ``CI=true``; a job that asks for them fails."""
from __future__ import annotations

import pytest

from tests.support.require_service import missing_when_required


def _outcome(monkeypatch, **env) -> str:
    for name in ("CI", "REQUIRE_SERVICES"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    try:
        missing_when_required("no store")
    except pytest.skip.Exception:
        return "skip"
    except pytest.fail.Exception:
        return "fail"
    raise AssertionError("neither skipped nor failed")


def test_a_missing_store_skips_with_nothing_set(monkeypatch) -> None:
    assert _outcome(monkeypatch) == "skip"


def test_ci_alone_never_turns_a_missing_store_into_a_failure(monkeypatch) -> None:
    assert _outcome(monkeypatch, CI="true") == "skip"


@pytest.mark.parametrize("env", [{"REQUIRE_SERVICES": "1"}, {"REQUIRE_SERVICES": "1", "CI": "true"}])
def test_the_jobs_opt_in_turns_it_into_a_failure(monkeypatch, env) -> None:
    assert _outcome(monkeypatch, **env) == "fail"
